// Package hub implements the Castorice companion service protocol on IPv4 loopback.
package hub

import (
	"bufio"
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const Desktop = "http://127.0.0.1:18573/api/v1/host"
const Development = "http://127.0.0.1:8000/api/v1/host"

var (
	ErrIdentity = errors.New("hub identity or endpoint mismatch")
	ErrProtocol = errors.New("invalid hub response")
	ErrExpired  = errors.New("pairing expired or denied")
	id32        = regexp.MustCompile("^[0-9a-f]{32}$")
	requestID   = regexp.MustCompile("^[a-zA-Z0-9_-]{16,96}$")
	identifier  = regexp.MustCompile("^[a-zA-Z0-9._-]{1,96}$")
	digestID    = regexp.MustCompile("^[0-9a-f]{64}$")
)

type HTTPError struct {
	Status int
	Code   string
}

func (e *HTTPError) Error() string { return fmt.Sprintf("hub HTTP %d %s", e.Status, e.Code) }
func IsStatus(err error, code int) bool {
	var e *HTTPError
	return errors.As(err, &e) && e.Status == code
}

func NewID() string { var id [16]byte; rand.Read(id[:]); return hex.EncodeToString(id[:]) }
func endpoint(root string) bool {
	u, err := url.Parse(root)
	if err != nil || u.Hostname() != "127.0.0.1" || root != "http://"+u.Host+"/api/v1/host" {
		return false
	}
	port, e := strconv.Atoi(u.Port())
	return e == nil && port > 0 && port < 65536
}

type Hub struct {
	Root           string `json:"-"`
	ID             string `json:"hub_id"`
	Service        string
	Protocol       int
	PairingVersion int `json:"pairing_version"`
}
type Client struct {
	root, token, client, instance string
	http                          *http.Client
}

func (c *Client) String() string     { return "[Castorice Hub]" }
func (c *Client) GoString() string   { return c.String() }
func (c *Client) Close()             { c.http.CloseIdleConnections() }
func (c *Client) InstanceID() string { return c.instance }

func transport(dial func(context.Context, string, string) (net.Conn, error)) *http.Client {
	return &http.Client{Transport: &http.Transport{Proxy: nil, DialContext: dial, IdleConnTimeout: 15 * time.Second, MaxResponseHeaderBytes: 32768, ResponseHeaderTimeout: 60 * time.Second, DisableCompression: true},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}
func public(root string) *Client { return &Client{root: root, http: transport(nil)} }
func (c *Client) call(ctx context.Context, path string, body any, accept, cursor string) (*http.Response, error) {
	if !endpoint(c.root) || !strings.HasPrefix(path, "/") || strings.Contains(path, "..") {
		return nil, ErrIdentity
	}
	var input io.Reader
	method := "GET"
	if body != nil {
		data, e := json.Marshal(body)
		if e != nil || len(data) > 2<<20 {
			return nil, ErrProtocol
		}
		method = "POST"
		input = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.root+path, input)
	if err != nil {
		return nil, err
	}
	if c.token != "" {
		req.Header.Set("Authorization", "Bearer "+c.token)
	}
	req.Header.Set("Accept", accept)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if cursor != "" {
		req.Header.Set("Last-Event-ID", cursor)
	}
	res, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	if res.StatusCode != 200 {
		defer res.Body.Close()
		var reply struct{ Detail struct{ Code string } }
		_ = json.NewDecoder(io.LimitReader(res.Body, 8192)).Decode(&reply)
		if !identifier.MatchString(reply.Detail.Code) {
			reply.Detail.Code = ""
		}
		return nil, &HTTPError{res.StatusCode, reply.Detail.Code}
	}
	return res, nil
}
func (c *Client) json(ctx context.Context, path string, body, out any) error {
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	res, e := c.call(ctx, path, body, "application/json", "")
	if e != nil {
		return e
	}
	defer res.Body.Close()
	data, e := io.ReadAll(io.LimitReader(res.Body, (16<<20)+1))
	if e != nil {
		return e
	}
	if len(data) > 16<<20 || !json.Valid(data) {
		return ErrProtocol
	}
	if out != nil {
		return json.Unmarshal(data, out)
	}
	return nil
}

func Probe(ctx context.Context, root string) (Hub, error) {
	ctx, cancel := context.WithTimeout(ctx, 2500*time.Millisecond)
	defer cancel()
	c := public(root)
	defer c.Close()
	h := Hub{Root: root}
	if e := c.json(ctx, "/discovery", nil, &h); e != nil {
		return Hub{}, e
	}
	if h.Service != "castorice-agent" || h.Protocol != 1 || h.PairingVersion != 1 || !id32.MatchString(h.ID) {
		return Hub{}, ErrProtocol
	}
	return h, nil
}
func Discover(ctx context.Context) []Hub {
	var result []Hub
	for _, root := range []string{Desktop, Development} {
		if h, e := Probe(ctx, root); e == nil {
			result = append(result, h)
		}
	}
	return result
}

// The JSON layout matches Studio's v1 linkRecord inside its existing DPAPI envelope.
type linkRecord struct {
	Version                         int
	Root, Hub, Client, Pair, Secret string
}
type Link struct{ record linkRecord }

func (*Link) String() string      { return "[protected Castorice link]" }
func (l *Link) GoString() string  { return l.String() }
func (l *Link) Root() string      { return l.record.Root }
func (l *Link) HubID() string     { return l.record.Hub }
func (l *Link) PairingID() string { return l.record.Pair }

// Restore accepts only bytes decrypted by a trusted application credential store.
func Restore(root, client string, raw []byte) (*Link, error) {
	var r linkRecord
	if json.Unmarshal(raw, &r) != nil || r.Version != 1 || !endpoint(root) || r.Root != root || r.Client != client ||
		!id32.MatchString(r.Pair) || !id32.MatchString(r.Hub) || !regexp.MustCompile("^[A-Za-z0-9_-]{43}$").MatchString(r.Secret) {
		return nil, ErrIdentity
	}
	return &Link{r}, nil
}
func Pair(ctx context.Context, h Hub, client string, grants []string, show func(string, time.Duration) error) (*Link, error) {
	if !endpoint(h.Root) || !id32.MatchString(h.ID) || show == nil {
		return nil, ErrIdentity
	}
	c := public(h.Root)
	defer c.Close()
	b := make([]byte, 32)
	rand.Read(b)
	secret := base64.RawURLEncoding.EncodeToString(b)
	hash := sha256.Sum256([]byte(secret))
	var r struct {
		PairID       string `json:"pairing_id"`
		Code, Ticket string
		TTL          int `json:"expires_in"`
		Interval     int
	}
	if grants == nil {
		grants = []string{}
	}
	e := c.json(ctx, "/pairings/start", map[string]any{"client_id": client, "hub_id": h.ID, "tools": grants, "verifier": hex.EncodeToString(hash[:])}, &r)
	if e != nil {
		return nil, e
	}
	if !id32.MatchString(r.PairID) || !regexp.MustCompile("^[0-9]{6}$").MatchString(r.Code) || r.TTL <= 0 || r.TTL > 180 {
		return nil, ErrProtocol
	}
	ttl := time.Duration(r.TTL) * time.Second
	ctx, cancel := context.WithTimeout(ctx, ttl)
	defer cancel()
	if e = show(r.Code, ttl); e != nil {
		return nil, e
	}
	tick := time.NewTicker(time.Second * time.Duration(max(2, min(10, r.Interval))))
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-tick.C:
		}
		var data struct{ Status string }
		e = c.json(ctx, "/pairings/status", map[string]string{"pairing_id": r.PairID, "ticket": r.Ticket}, &data)
		if IsStatus(e, 429) {
			continue
		}
		if e != nil {
			return nil, e
		}
		if data.Status == "approved" {
			return &Link{linkRecord{1, h.Root, h.ID, client, r.PairID, secret}}, nil
		}
		if data.Status != "pending" {
			return nil, ErrExpired
		}
	}
}

// Bind the challenge and all bearer requests to the same TCP connection.
func (r linkRecord) dial(ctx context.Context, network, addr string) (net.Conn, error) {
	if r.Root != "http://"+addr+"/api/v1/host" {
		return nil, ErrIdentity
	}
	d := net.Dialer{Timeout: 3 * time.Second}
	conn, e := d.DialContext(ctx, "tcp4", addr)
	if e != nil {
		return nil, e
	}
	ok := false
	defer func() {
		if !ok {
			conn.Close()
		}
	}()
	conn.SetDeadline(time.Now().Add(4 * time.Second))
	nonce := NewID() + NewID()
	payload, _ := json.Marshal(map[string]string{"nonce": nonce, "pairing_id": r.Pair})
	req, _ := http.NewRequestWithContext(ctx, "POST", r.Root+"/pairings/proof", bytes.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	if e = req.Write(conn); e != nil {
		return nil, e
	}
	reader := bufio.NewReader(conn)
	res, e := http.ReadResponse(reader, req)
	if e != nil {
		return nil, e
	}
	if res.StatusCode != 200 || res.Close {
		return nil, ErrIdentity
	}
	data, e := io.ReadAll(io.LimitReader(res.Body, 2049))
	if e != nil || len(data) > 2048 || reader.Buffered() != 0 {
		return nil, ErrIdentity
	}
	res.Body.Close()
	var reply struct{ Proof string }
	if json.Unmarshal(data, &reply) != nil {
		return nil, ErrIdentity
	}
	key := sha256.Sum256([]byte(r.Secret))
	mac := hmac.New(sha256.New, key[:])
	mac.Write([]byte("castorice-hub-v1:" + r.Hub + ":" + r.Pair + ":" + nonce))
	got, e := hex.DecodeString(reply.Proof)
	if e != nil || !hmac.Equal(got, mac.Sum(nil)) {
		return nil, ErrIdentity
	}
	conn.SetDeadline(time.Time{})
	ok = true
	return conn, nil
}
func (l *Link) Connect(ctx context.Context) (*Client, error) {
	r := l.record
	if !endpoint(r.Root) || r.Version != 1 {
		return nil, ErrIdentity
	}
	c := &Client{root: r.Root, client: r.Client, instance: NewID(), http: transport(r.dial), token: "cst1." + r.Pair + "." + r.Secret}
	if _, err := c.Capabilities(ctx); err != nil {
		c.Close()
		return nil, err
	}
	return c, nil
}

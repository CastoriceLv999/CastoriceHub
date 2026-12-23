import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
import test_host_pairing as hp
from configuration import Configuration
from agent.service import Service
from agent.native_reviews import NativeReviews
from providers import modelbest


class SharedSettings(unittest.TestCase):
    server=hp.PairingTests.server
    configure=hp.PairingTests.configure
    discover=hp.PairingTests.discover
    pair=hp.PairingTests.pair
    review=hp.PairingTests.review
    start=hp.PairingTests.start
    revoke=hp.PairingTests.revoke
    def setUp(self):
        hp.PairingTests.setUp(self)

    def test_shared(self):
        config=Configuration(self.path.parent)
        svc=Service()
        svc.configuration=config
        decision=['once']
        cards=[]
        def show(window,card,stop):
            cards.append(card.summary)
            return decision[0],None
        svc.native_reviews=NativeReviews(self.path.parent,locate=lambda *args: SimpleNamespace(current=lambda:True),show=show)
        url=hp.ROOT+'/configuration'
        with patch('agent.md_bridge.Service',return_value=svc),self.server():
            _,first=self.pair('castorice-md')
            second,other=self.pair('castorice-other')
            self.assertIn(self.client.get(url).status_code,[401,403])
            read=lambda h:self.client.get(url,headers=h).raise_for_status().json()
            def post(data,h=first):
                return self.client.post(url,headers=h,json=data)
            a=read(first)
            self.assertEqual(a,read(other))
            data=dict(owner_window=123,revision=a['revision'],mode='modelbest',api_key='dummy-configuration-test',modelbest_model=modelbest.VISION[0])
            self.assertIn(post(data,{}).status_code,[401,403])
            self.assertEqual(post(dict(data,modelbest_model=modelbest.TEXT[0])).status_code,422)
            self.assertEqual(post(dict(data,base_url='https://invalid.invalid')).status_code,422)
            decision[0]='deny'
            self.assertEqual(post(data).status_code,403)
            self.assertEqual(a,read(first))
            decision[0]='once'
            b=post(data).raise_for_status().json()
            self.assertEqual(read(other),b)
            self.assertEqual(config.runtime('agent')['provider'],'modelbest')
            self.assertTrue(b['modelbest_ready'])
            self.assertNotIn(data['api_key'],str(b)+str(cards))
            self.assertNotIn('secret',str(b))
            self.assertEqual(post(data).status_code,409)
            c=post(dict(mode='offline',revision=b['revision'],owner_window=123),other).raise_for_status().json()
            self.assertEqual(c,read(first))
            self.assertEqual(c['mode'],'offline')
            self.assertEqual(config.connection('modelbest_cn')['api_key'],data['api_key'])
            self.revoke(second).raise_for_status()
            self.assertEqual(self.client.get(url,headers=other).status_code,401)

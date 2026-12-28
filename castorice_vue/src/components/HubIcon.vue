<template>
  <svg :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor"
       stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"
       aria-hidden="true" focusable="false" class="hub-icon">
    <path :d="paths[name] || paths.sparkles" />
  </svg>
</template>

<script>
const paths = Object.freeze({
  "home": "M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z",
  "chat": "M20 14a4 4 0 0 1-4 4H9l-6 3V7a4 4 0 0 1 4-4h9a4 4 0 0 1 4 4ZM7 9h9M7 13h5",
  "image": "M3 5Q3 3 5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2ZM3 16l5-5 6 6 3-3 4 4M16 6a2 2 0 1 0 0 4 2 2 0 1 0 0-4",
  "team": "M9 12a4 4 0 1 1 0-8 4 4 0 0 1 0 8ZM2 21v-2q0-4 7-4t7 4v2m0-17a4 4 0 0 1 0 8m2 3q4 1 4 6",
  "apps": "M4 4h6v6H4zM14 14h6v6h-6zM4 14h6v6H4zM17 3v8m-4-4h8",
  "cloud": "M7 18a5 5 0 0 1-1-10 6 6 0 0 1 12 2 4 4 0 0 1 0 8Z",
  "cpu": "M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
  "settings": "M3 7h9m6 0h3M3 17h3m6 0h9M15 4a3 3 0 1 1 0 6 3 3 0 1 1 0-6M9 14a3 3 0 1 1 0 6 3 3 0 1 1 0-6",
  "bell": "M5 10a7 7 0 0 1 14 0v4l2 4H3l2-4ZM10 21h4",
  "chevron": "m9 5 7 7-7 7",
  "down": "m5 9 7 7 7-7",
  "check": "m4 13 5 5L20 6",
  "plus": "M12 4v16M4 12h16",
  "x": "m5 5 14 14M5 19 19 5",
  "sparkles": "M11 4Q12 12 20 13Q12 14 11 22Q10 14 2 13Q10 12 11 4ZM19 2v6M16 5h6",
  "lock": "M5 10h14v11H5ZM8 10V7a4 4 0 0 1 8 0v3",
  "send": "M12 20V4M5 11l7-7 7 7",
  "code": "m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16",
  "book": "M4 3h14v18H4zM8 3v18m3-13h4",
  "pause": "M8 5v14M16 5v14",
  "play": "M7 4l12 8-12 8Z",
  "refresh": "M20 10a8 8 0 0 0-14-4L3 9m0-6v6h6m-5 5a8 8 0 0 0 14 4l3-3m0 6v-6h-6",
  "eye": "M2 12q10-16 20 0-10 16-20 0Zm10-3a3 3 0 1 1 0 6 3 3 0 1 1 0-6",
  "clock": "M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18Zm0 4v5l3 2",
  "user": "M12 12a4.5 4.5 0 1 0 0-9 4.5 4.5 0 1 0 0 9ZM4 21q0-6 8-6t8 6",
  "plug": "M9 3v5m6-5v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4",
  "palette": "M12 3a9 9 0 1 0 0 18q3-1 1-4t3-3h2q6 0 3-6-3-5-9-5ZM7 12v.2M10 8v.2M15 7v.2M18 10v.2",
  "info": "M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18Zm0 5v.1M11 12h1v4h1",
  "key": "M16 3a5.5 5.5 0 1 1-2.4 10.45L11 16H8v3H6v2H3v-4l8-8A5.5 5.5 0 0 1 16 3Zm1 4v.1",
  "tool": "M21 6l-4 4-3-3 4-4a6 6 0 0 0-8 7L3 17a2.8 2.8 0 1 0 4 4l7-7a6 6 0 0 0 7-8Z",
  "link": "M10 13a4 4 0 0 1 0-6l3-3a5 5 0 1 1 7 7l-2 2m-4-2a4 4 0 0 1 0 6l-3 3a5 5 0 0 1-7-7l2-2",
  "trash": "M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15M10 10v7m4-7v7",
  "copy": "M9 9H21V21H9ZM5 15H3V3h12v2",
  "alert": "M12 3 2 21h20L12 3Zm0 6v5m0 3v.2",
  "folder": "M3 5h7l2 2h9v12H3Z",
  "search": "M10 3a7 7 0 1 0 .1 14A7 7 0 0 0 10 3Zm5 12 6 6",
  "shield": "M12 2 4 5v6q0 7 8 11 8-4 8-11V5ZM8 11l3 3 5-5",
  "bot": "M12 3v4M6 7h12a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V9a2 2 0 0 1 2-2ZM9 12v2m6-2v2M2 12v3m20-3v3",
  "globe": "M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18ZM3 12h18M12 3q-8 9 0 18 8-9 0-18Z",
  "monitor": "M3 4h18v13H3ZM12 17v4m-4 0h8",
  "edit": "m14 6 4 4M4 20l4-1L21 6l-4-4L4 15ZM13 20h8",
  "history": "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v5l3 2",
  "stop": "M6 6h12v12H6z",
  "attach": "M20 11 11 20A6 6 0 0 1 3 12l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l8-8",
  "file": "M5 3h9l5 5v13H5zM14 3v6h5M9 13h6m-6 4h4",
  "expand": "M3 9V3h6M15 3h6v6M21 15v6h-6M9 21H3v-6",
  "back": "M20 12H4M11 5l-7 7 7 7",
  "sidebar": "M3 6q0-2 2-2h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2ZM9 4v16",
  "video": "M3 5h12v14H3zM15 10l6-3v10l-6-3",
  "music": "M9 18V6l11-3v12M9 18a3 3 0 1 1-3-3h3M20 15a3 3 0 1 1-3-3h3",
  "download": "M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5",
  "dots": "M5 12v.2m7-.2v.2m7-.2v.2",
  "eyeOff": "M3 3l18 18M6 6q-3 2-4 6 8 12 16 6M10 5q7-2 12 7l-2 3",
  "collapse": "M3 9h6V3m6 0v6h6m0 6h-6v6m-6 0v-6H3",
  "up": "m5 15 7-7 7 7"
})
export default {
  name: 'HubIcon',
  props: {name: {type: String, required: true}, size: {type: [Number,String],default: 19}},
  setup: () => ({ paths })
}
</script>

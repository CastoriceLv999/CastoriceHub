<template>
  <TransitionGroup name="hub-review" appear
    @before-enter="unlock" @before-leave="lock" @leave-cancelled="unlock">
    <slot />
  </TransitionGroup>
</template>

<script setup>
// Leaving requests must no longer be actionable by keyboard or pointer.
const lock = el => { el.inert = true }
const unlock = el => { el.inert = false }
</script>

<style>
@media (prefers-reduced-motion: no-preference) {
  .hub-review-enter-active, .hub-review-leave-active {
    transform-origin: left center;
  }
  .hub-review-enter-active {
    animation: hub-review-in 560ms both;
  }
  .hub-review-leave-active {
    pointer-events: none;
    animation: hub-review-out 340ms cubic-bezier(.35, 0, .5, 1) both;
  }
  @keyframes hub-review-in {
    from { transform: translateY(-8px) scaleX(.865); opacity: 0; animation-timing-function: cubic-bezier(.32,.1,.4,1); }
    62% { transform: translateY(1px) scaleX(1.016); opacity: 1; animation-timing-function: ease-in-out; }
    to { transform: none; opacity: 1; }
  }
  @keyframes hub-review-out {
    from { transform: none; opacity: 1; }
    to { transform: translateY(-5px) scaleX(.925); opacity: 0; }
  }
}
</style>

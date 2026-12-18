<script setup lang="ts">
const emit = defineEmits<{
  key: [key: string]
  backspace: []
  clear: []
  save: []
}>()

const rows = [
  ['7', '8', '9', '÷'],
  ['4', '5', '6', '×'],
  ['1', '2', '3', '＋'],
]
const operatorKey: Record<string, string> = { '÷': '/', '×': '*', '＋': '+' }
</script>

<template>
  <div class="keypad">
    <div class="keypad-main">
      <div v-for="row in rows" :key="row.join('')" class="keypad-row">
        <button
          v-for="key in row" :key="key" type="button" class="key" :data-key="key"
          :class="{ operator: key in operatorKey }"
          @click="emit('key', operatorKey[key] || key)"
        >{{ key }}</button>
      </div>
      <div class="keypad-row">
        <button class="key zero" data-key="0" @click="emit('key', '0')">0</button>
        <button class="key" data-key="." @click="emit('key', '.')">.</button>
        <button class="key operator" data-key="-" @click="emit('key', '-')">−</button>
      </div>
    </div>
    <div class="keypad-side">
      <button class="key" aria-label="退格" @click="emit('backspace')">⌫</button>
      <button class="key" @click="emit('clear')">C</button>
      <button class="key save" :disabled="false" @click="emit('save')">确定</button>
    </div>
  </div>
</template>

<style scoped>
.keypad { display: flex; flex: none; background: var(--l-surface); }
.keypad-main { flex: 4; min-width: 0; }
.keypad-side { flex: 1; min-width: 0; }
.keypad-row { display: flex; }
.key {
  flex: 1; min-width: 0; height: 58px; display: grid; place-items: center;
  font-size: 21px; font-weight: 500; background: var(--l-surface);
  border-top: 1px solid var(--l-line-soft);
}
.key:active { background: var(--l-surface-variant); }
.key.operator { color: var(--l-primary-deep); background: var(--l-primary-container); font-size: 19px; font-weight: 600; }
.key.zero { flex: 2; }
.keypad-side .key { width: 100%; }
.key.save {
  height: 116px; background: var(--l-accent); color: var(--l-on-accent);
  font-size: 16px; font-weight: 700; border-top: 0;
}
@media (max-height: 680px) {
  .key { height: 50px; }
  .key.save { height: 100px; }
}
</style>

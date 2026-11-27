<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  fetchSeckillConfig,
  resetSeckillConfig,
  updateSeckillConfig,
  type SeckillConfigResponse,
  type SeckillTunableSchema,
  type SeckillValue,
} from '@/api'

/**
 * 抢购参数在线调整。
 *
 * 数据全部来自后端白名单（/admin/seckill/config）：
 * - schema 决定怎么渲染（int/float/bool/str + 范围 + 单位 + 说明）
 * - values 是当前生效值；只有改动过的键才会 PATCH
 * - PATCH 是整批校验：任一项越界/类型错，整批不生效
 *
 * 生效边界：一轮齐射/一场任务开头读到的局部变量不会中途变，
 * 所以调完要等「下一个任务」才生效 —— 开抢前几分钟改。
 */

const config = ref<SeckillConfigResponse | null>(null)
const draft = ref<Record<string, SeckillValue>>({})
const loading = ref(false)
const saving = ref(false)
const error = ref<string | null>(null)
const toast = ref<{ text: string; tone: 'ok' | 'bad' } | null>(null)
let toastTimer: number | undefined

const PRESETS: Array<{
  id: string
  name: string
  desc: string
  values: Record<string, SeckillValue>
}> = [
  {
    id: 'ref-browser',
    name: '参考成功参数（浏览器内 JS）',
    desc: '2026-10-09 10:00 场实测成单：并发 10 / 间隔 20ms / 提前 3s 起打 / 持续 10s。'
      + '不追求精确落点，用 3 秒提前量覆盖时钟误差。',
    values: {
      purchase_mode: 'browser',
      seckill_fanout_enabled: false,
      seckill_concurrency: 10,
      seckill_round_interval_ms: 20,
      seckill_duration: 10,
      seckill_advance_ms: 3000,
      seckill_abort_on_success: true,
    },
  },
  {
    id: 'http-single-ip',
    name: '单 IP 保守（HTTP）',
    desc: '没有多 IP 出口时用这套：共享闸 3 个在途、单卡并发 1、间隔 300ms。'
      + '少而准，避免一起被 408 打进惩罚态。',
    values: {
      purchase_mode: 'http',
      seckill_http_max_inflight_direct: 3,
      seckill_http_start_concurrency: 1,
      seckill_http_concurrency: 1,
      seckill_http_burst_concurrency: 1,
      seckill_http_interval_ms: 300,
      seckill_http_adaptive_advance: true,
      seckill_abort_on_success: true,
      seckill_duration: 12,
    },
  },
]

const groups = computed(() => {
  const schema = config.value?.schema ?? []
  const order: string[] = []
  const bucket = new Map<string, SeckillTunableSchema[]>()
  for (const item of schema) {
    if (!bucket.has(item.group)) {
      bucket.set(item.group, [])
      order.push(item.group)
    }
    bucket.get(item.group)!.push(item)
  }
  return order.map((name) => ({ name, items: bucket.get(name)! }))
})

const dirtyKeys = computed(() => {
  const base = config.value?.values ?? {}
  return Object.keys(draft.value).filter((key) => draft.value[key] !== base[key])
})

const dirtyCount = computed(() => dirtyKeys.value.length)

const modeLabel = computed(() => {
  const mode = String(config.value?.values['purchase_mode'] ?? '')
  return mode === 'http' ? 'HTTP' : '浏览器'
})

function notify(text: string, tone: 'ok' | 'bad' = 'ok') {
  toast.value = { text, tone }
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => (toast.value = null), 3200)
}

function applyConfig(data: SeckillConfigResponse) {
  config.value = data
  draft.value = { ...data.values }
}

async function load() {
  loading.value = true
  error.value = null
  try {
    applyConfig(await fetchSeckillConfig())
  } catch (err) {
    error.value = err instanceof Error ? err.message : '加载抢购参数失败'
  } finally {
    loading.value = false
  }
}

async function save() {
  if (!dirtyCount.value) {
    notify('没有改动', 'ok')
    return
  }
  const payload: Record<string, SeckillValue> = {}
  for (const key of dirtyKeys.value) {
    const value = draft.value[key]
    if (value !== undefined) payload[key] = value
  }
  saving.value = true
  error.value = null
  try {
    applyConfig(await updateSeckillConfig(payload))
    notify(`已保存 ${Object.keys(payload).length} 项（下一个抢购任务生效）`, 'ok')
  } catch (err) {
    error.value = err instanceof Error ? err.message : '保存失败'
    notify('保存失败：参数未生效', 'bad')
  } finally {
    saving.value = false
  }
}

async function resetAll() {
  if (!window.confirm('恢复所有抢购参数为默认值？（抢购通道保持不变）')) return
  saving.value = true
  error.value = null
  try {
    applyConfig(await resetSeckillConfig(false))
    notify('已恢复默认值', 'ok')
  } catch (err) {
    error.value = err instanceof Error ? err.message : '恢复失败'
  } finally {
    saving.value = false
  }
}

function applyPreset(id: string) {
  const preset = PRESETS.find((item) => item.id === id)
  if (!preset) return
  draft.value = { ...draft.value, ...preset.values }
  notify(`已套用「${preset.name}」，记得点保存`, 'ok')
}

function revertDraft() {
  if (!config.value) return
  draft.value = { ...config.value.values }
}

function onNumberInput(item: SeckillTunableSchema, event: Event) {
  const raw = (event.target as HTMLInputElement).value
  if (raw === '') {
    draft.value[item.key] = item.kind === 'float' ? 0 : 0
    return
  }
  const parsed = Number(raw)
  draft.value[item.key] = item.kind === 'int' ? Math.round(parsed) : parsed
}

function onBoolInput(item: SeckillTunableSchema, event: Event) {
  draft.value[item.key] = (event.target as HTMLInputElement).checked
}

function onTextInput(item: SeckillTunableSchema, event: Event) {
  draft.value[item.key] = (event.target as HTMLInputElement).value
}

function isDirty(key: string) {
  return config.value ? draft.value[key] !== config.value.values[key] : false
}

function sourceOf(key: string) {
  const src = config.value?.source?.[key]
  return src === 'runtime' ? '在线设置' : '环境默认'
}

onMounted(load)
</script>

<template>
  <section class="seckill-page">
    <header class="page-head">
      <div>
        <h1>抢购参数</h1>
        <p class="sub">
          共 {{ config?.schema.length ?? 0 }} 项可在线调整；改动对<strong>下一个抢购任务</strong>生效，
          建议在开抢前几分钟设置。
        </p>
      </div>
      <div class="head-actions">
        <button class="btn ghost" type="button" :disabled="loading" @click="load">
          {{ loading ? '刷新中…' : '重新读取' }}
        </button>
        <button class="btn ghost" type="button" :disabled="saving" @click="revertDraft">
          撤销改动
        </button>
        <button class="btn danger" type="button" :disabled="saving" @click="resetAll">
          恢复默认
        </button>
        <button class="btn primary" type="button" :disabled="saving || !dirtyCount" @click="save">
          {{ saving ? '保存中…' : `保存${dirtyCount ? `（${dirtyCount}）` : ''}` }}
        </button>
      </div>
    </header>

    <p v-if="error" class="banner bad">{{ error }}</p>
    <p v-if="toast" class="banner" :class="toast.tone">{{ toast.text }}</p>

    <div class="summary">
      <div class="chip">
        <span class="chip-label">当前通道</span>
        <span class="chip-value">{{ modeLabel }}</span>
      </div>
      <div class="chip">
        <span class="chip-label">每场张数</span>
        <span class="chip-value">{{ draft['purchase_batch_size'] ?? '—' }}</span>
      </div>
      <div class="chip">
        <span class="chip-label">配置文件</span>
        <span class="chip-value mono">{{ config?.path ?? '—' }}</span>
      </div>
    </div>

    <div class="presets">
      <span class="presets-title">快速套用</span>
      <div
        v-for="preset in PRESETS"
        :key="preset.id"
        class="preset"
        role="button"
        tabindex="0"
        @click="applyPreset(preset.id)"
        @keyup.enter="applyPreset(preset.id)"
      >
        <strong>{{ preset.name }}</strong>
        <span>{{ preset.desc }}</span>
      </div>
    </div>

    <div v-for="group in groups" :key="group.name" class="group">
      <h2>{{ group.name }}</h2>
      <div class="rows">
        <div v-for="item in group.items" :key="item.key" class="row" :class="{ dirty: isDirty(item.key) }">
          <div class="row-main">
            <div class="row-title">
              <span class="key">{{ item.key }}</span>
              <span class="badge">{{ sourceOf(item.key) }}</span>
            </div>
            <p class="doc">{{ item.doc }}</p>
            <p class="range">
              <template v-if="item.min !== null || item.max !== null">
                范围 {{ item.min ?? '—' }} ~ {{ item.max ?? '—' }} {{ item.unit }}
              </template>
              <template v-else-if="item.choices">可选：{{ item.choices.join(' / ') }}</template>
              <template v-else>{{ item.unit || '开关' }}</template>
            </p>
          </div>
          <div class="row-input">
            <select
              v-if="item.choices"
              :value="String(draft[item.key])"
              @change="onTextInput(item, $event)"
            >
              <option v-for="choice in item.choices" :key="choice" :value="choice">
                {{ choice }}
              </option>
            </select>
            <input
              v-else-if="item.kind === 'bool'"
              type="checkbox"
              :checked="Boolean(draft[item.key])"
              @change="onBoolInput(item, $event)"
            />
            <input
              v-else
              type="number"
              :step="item.kind === 'float' ? 0.01 : 1"
              :value="draft[item.key]"
              @input="onNumberInput(item, $event)"
            />
            <span v-if="!item.choices && item.kind !== 'bool'" class="unit">{{ item.unit }}</span>
          </div>
        </div>
      </div>
    </div>

    <p class="foot-note">
      参数说明与取值依据见仓库 <code>audit/SINGLE-IP-PLAN.md</code> 与
      <code>audit/SECKILL-CHANNEL.md</code>；越界或类型不符时后端会整批拒绝。
    </p>
  </section>
</template>

<style scoped>
.seckill-page {
  padding: 24px 28px 48px;
  color: #e6eaf2;
}
.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 14px;
}
.page-head h1 {
  margin: 0 0 6px;
  font-size: 22px;
  font-weight: 650;
}
.sub {
  margin: 0;
  font-size: 13px;
  color: #98a2b3;
}
.head-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.btn {
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.14);
  background: rgba(255, 255, 255, 0.04);
  color: #e6eaf2;
  font-size: 13px;
  padding: 7px 14px;
  cursor: pointer;
}
.btn:hover:not(:disabled) {
  border-color: rgba(255, 255, 255, 0.3);
}
.btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.btn.primary {
  background: #2f6bff;
  border-color: #2f6bff;
  color: #fff;
}
.btn.danger {
  border-color: rgba(255, 99, 99, 0.5);
  color: #ff9a9a;
}
.banner {
  margin: 0 0 12px;
  padding: 9px 12px;
  border-radius: 8px;
  font-size: 13px;
}
.banner.ok {
  background: rgba(46, 160, 67, 0.16);
  color: #7ee2a8;
}
.banner.bad {
  background: rgba(255, 82, 82, 0.14);
  color: #ffb3b3;
}
.summary {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
.chip {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.08);
}
.chip-label {
  font-size: 11px;
  color: #8b95a7;
}
.chip-value {
  font-size: 14px;
  font-weight: 600;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 12px;
  font-weight: 400;
  color: #b9c2d0;
}
.presets {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  align-items: stretch;
  margin-bottom: 18px;
}
.presets-title {
  align-self: center;
  font-size: 12px;
  color: #8b95a7;
}
.preset {
  max-width: 380px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px dashed rgba(120, 160, 255, 0.45);
  background: rgba(47, 107, 255, 0.08);
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.preset:hover {
  background: rgba(47, 107, 255, 0.16);
}
.preset strong {
  font-size: 13px;
}
.preset span {
  font-size: 12px;
  color: #a7b1c2;
  line-height: 1.45;
}
.group {
  margin-bottom: 18px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 12px;
  overflow: hidden;
}
.group h2 {
  margin: 0;
  padding: 10px 14px;
  font-size: 13px;
  font-weight: 600;
  background: rgba(255, 255, 255, 0.04);
  color: #cfd6e4;
}
.rows {
  display: flex;
  flex-direction: column;
}
.row {
  display: flex;
  gap: 16px;
  align-items: center;
  padding: 10px 14px;
  border-top: 1px solid rgba(255, 255, 255, 0.05);
}
.row.dirty {
  background: rgba(47, 107, 255, 0.09);
}
.row-main {
  flex: 1;
  min-width: 0;
}
.row-title {
  display: flex;
  align-items: center;
  gap: 8px;
}
.key {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 12.5px;
  color: #dfe6f3;
}
.badge {
  font-size: 10.5px;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.08);
  color: #9aa5b6;
}
.doc {
  margin: 4px 0 0;
  font-size: 12.5px;
  color: #a7b1c2;
}
.range {
  margin: 3px 0 0;
  font-size: 11.5px;
  color: #7d8798;
}
.row-input {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 168px;
  justify-content: flex-end;
}
.row-input input[type='number'],
.row-input select {
  width: 118px;
  padding: 6px 8px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.16);
  background: rgba(0, 0, 0, 0.28);
  color: #e6eaf2;
  font-size: 13px;
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
}
.row-input input[type='checkbox'] {
  width: 18px;
  height: 18px;
  accent-color: #2f6bff;
  cursor: pointer;
}
.unit {
  font-size: 11.5px;
  color: #7d8798;
  min-width: 28px;
}
.foot-note {
  margin: 8px 0 0;
  font-size: 12px;
  color: #7d8798;
}
.foot-note code {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  color: #a9b6cc;
}
@media (max-width: 760px) {
  .row {
    flex-direction: column;
    align-items: flex-start;
  }
  .row-input {
    flex: 0 0 auto;
    justify-content: flex-start;
  }
}
</style>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  ApiError, downloadReportExport, listReportExports, retryReportExport, submitAnalysisExport,
  type AnalysisSelection, type MemberCredential, type ReportExport,
} from '@/services/api'

const props = defineProps<{
  member: MemberCredential
  selection: AnalysisSelection | null
}>()
const reports = ref<ReportExport[]>([])
const nextCursor = ref<string | null>(null)
const busy = ref(false)
const error = ref('')
const statusLabel: Record<ReportExport['status'], string> = {
  pending_dispatch: '已提交，等待生成',
  queued: '排队中',
  running: '生成中',
  retrying: '等待重试',
  ready: '可下载',
  failed: '生成失败',
  revoked: '权限已变更，已停止生成',
}

async function perform(action: () => Promise<void>) {
  busy.value = true
  error.value = ''
  try {
    await action()
  } catch (err) {
    error.value = err instanceof ApiError && err.status === 401
      ? '请重新登录后查看报告'
      : '报告操作失败，请重试'
  } finally {
    busy.value = false
  }
}

function refresh() {
  return perform(async () => {
    const page = await listReportExports(props.member)
    reports.value = page.reports
    nextCursor.value = page.nextCursor
  })
}

function loadOlder() {
  const before = nextCursor.value
  if (!before) return
  return perform(async () => {
    const page = await listReportExports(props.member, before)
    const loaded = new Set(reports.value.map(report => report.id))
    reports.value = [...reports.value, ...page.reports.filter(report => !loaded.has(report.id))]
    nextCursor.value = page.nextCursor
  })
}

function submit() {
  const selection = props.selection
  if (!selection) return
  return perform(async () => {
    const report = await submitAnalysisExport(selection, props.member)
    reports.value = [report, ...reports.value.filter((item) => item.id !== report.id)]
  })
}

function download(report: ReportExport) {
  return perform(async () => {
    const blob = await downloadReportExport(report.id, props.member)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `datacrew-${report.id}.html`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 0)
  })
}

function retry(report: ReportExport) {
  return perform(async () => {
    const updated = await retryReportExport(report.id, props.member)
    reports.value = reports.value.map(item => item.id === updated.id ? updated : item)
  })
}

onMounted(refresh)
</script>

<template>
  <section class="card reports">
    <div class="heading">
      <h3>我的分析报告</h3>
      <div class="actions">
        <button v-if="selection" type="button" class="btn btn-sm" :disabled="busy" @click="submit">
          导出当前分析
        </button>
        <button type="button" class="btn btn-ghost btn-sm" :disabled="busy" @click="refresh">
          刷新状态
        </button>
      </div>
    </div>
    <p v-if="error" class="report-error" role="alert">{{ error }}</p>
    <ul v-if="reports.length" class="report-list">
      <li v-for="report in reports" :key="report.id">
        <span>{{ report.question }}</span>
        <span class="status" :class="report.status">{{ statusLabel[report.status] }}</span>
        <button v-if="report.status === 'ready'" type="button" class="btn btn-ghost btn-sm"
          :disabled="busy" @click="download(report)">下载报告</button>
        <button v-if="report.status === 'failed'" type="button" class="btn btn-ghost btn-sm"
          :disabled="busy" @click="retry(report)">重试这份报告</button>
      </li>
    </ul>
    <button v-if="nextCursor" type="button" class="btn btn-ghost btn-sm"
      :disabled="busy" @click="loadOlder">加载更早报告</button>
  </section>
</template>

<style scoped>
.heading, .actions, .report-list li { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.heading { justify-content: space-between; }
.heading h3 { margin: 0; }
.report-list { margin: 12px 0; padding: 0; list-style: none; }
.report-list li { padding: 12px 0; border-top: 1px solid var(--border); }
.report-list li > :first-child { flex: 1 1 180px; min-width: 0; overflow-wrap: anywhere; }
.status { font-size: var(--text-sm); color: var(--text-dim); }
.status.ready { color: var(--ok); }
.status.failed, .report-error { color: var(--err); }
</style>

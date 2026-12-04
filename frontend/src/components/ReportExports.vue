<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  ApiError, downloadReportExport, listReportExports, submitAnalysisExport,
  type AnalysisSelection, type MemberCredential, type ReportExport,
} from '@/services/api'

const props = defineProps<{
  member: MemberCredential
  selection: AnalysisSelection | null
}>()
const reports = ref<ReportExport[]>([])
const busy = ref(false)
const error = ref('')
const statusLabel: Record<ReportExport['status'], string> = {
  queued: '排队中',
  running: '生成中',
  retrying: '等待重试',
  ready: '可下载',
  failed: '生成失败',
  revoked: '因权限变更终止',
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
  return perform(async () => { reports.value = await listReportExports(props.member) })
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
        <span>{{ statusLabel[report.status] }}</span>
        <button v-if="report.status === 'ready'" type="button" class="btn btn-ghost btn-sm"
          :disabled="busy" @click="download(report)">下载 HTML</button>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.reports { padding: 14px; }
.heading, .actions, .report-list li { display: flex; align-items: center; gap: 10px; }
.heading { justify-content: space-between; flex-wrap: wrap; }
.heading h3 { margin: 0; font-size: 14px; }
.report-list { padding: 0; }
.report-list li { padding: 8px 0; border-top: 1px solid var(--border); }
.report-list li :first-child { flex: 1; overflow-wrap: anywhere; }
.report-error { color: var(--err); }
</style>

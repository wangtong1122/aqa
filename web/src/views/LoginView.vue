<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { ButtonInstance, InputInstance } from 'element-plus'
import { ArrowRight, Check, ChevronDown, Eye, EyeOff, KeyRound, LockKeyhole, UserRound } from '@lucide/vue'
import { useAppStore } from '@/stores/app'

const router = useRouter()
const route = useRoute()
const store = useAppStore()

const form = reactive({
  username: '',
  password: '',
})
const submitting = ref(false)
const passwordVisible = ref(false)
const invalidField = ref<keyof typeof form | null>(null)
const errorMsg = ref('')
const filledAccount = ref('')
const usernameInputRef = ref<InputInstance | null>(null)
const passwordInputRef = ref<InputInstance | null>(null)
const submitBtnRef = ref<ButtonInstance | null>(null)

const demoAccounts = import.meta.env.DEV ? [
  { username: 'admin', password: 'Admin@123456', role: '平台管理员（全项目权限）' },
  { username: 'qa_wang', password: 'Qa@123456', role: '质量工程师（读写权限）' },
] : []

function clearFeedback() {
  invalidField.value = null
  errorMsg.value = ''
  filledAccount.value = ''
}

function fillAccount(username: string, password: string) {
  clearFeedback()
  passwordVisible.value = false
  form.username = username
  form.password = password
  filledAccount.value = username
  submitBtnRef.value?.ref?.focus()
}

async function handleLogin() {
  if (submitting.value) return
  invalidField.value = null
  errorMsg.value = ''
  if (!form.username.trim()) {
    invalidField.value = 'username'
    usernameInputRef.value?.focus()
    return
  }
  if (!form.password) {
    invalidField.value = 'password'
    passwordInputRef.value?.focus()
    return
  }
  submitting.value = true
  try {
    await store.login(form.username.trim(), form.password)
    ElMessage.success('登录成功')
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/cockpit'
    await router.replace(redirect || '/cockpit')
  } catch (err) {
    errorMsg.value = err instanceof Error ? err.message : '登录失败，请检查账号或密码'
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <main class="login-page">
    <div class="login-panel">
      <section class="intro" aria-label="AQA AI 质量保障平台">
        <div class="brand">
          <img src="@/assets/aqa.svg" alt="" />
          <div>
            <div class="brand-name"><strong>AQA</strong> AI 质量保障平台</div>
            <div class="brand-full" lang="en">AI Quality Assurance</div>
          </div>
        </div>
        <p class="tagline">AI 驱动的自动化测试</p>
        <p class="description">根据需求和代码生成用例与脚本，<br />执行回归测试、复现缺陷并评估上线风险。</p>

        <div class="workflow">
          <svg viewBox="0 0 480 260" preserveAspectRatio="none" aria-hidden="true">
            <path
              v-for="i in 22" :key="i"
              :d="`M -40 ${180 + i * 8} C 105 ${20 + i * 8} 234 ${350 - i * 8} 530 ${10 + i * 8}`"
              fill="none" stroke="currentColor" stroke-opacity=".2" stroke-width=".8"
            />
            <path d="M-40 194 C12 192 25 140 80 140 S180 117 240 105 S326 38 400 54 S480 34 530 -10"
              fill="none" stroke="currentColor" stroke-width="1.8" />
          </svg>
          <ol aria-label="测试流程">
            <li>用例生成</li>
            <li>自动执行</li>
            <li>质量评估</li>
          </ol>
        </div>
      </section>

      <section class="login-area" aria-labelledby="login-title">
        <h1 id="login-title">欢迎回来</h1>
        <p class="subtitle">登录 AQA 测试工作区</p>
        <form @submit.prevent="handleLogin">
          <div class="field">
            <label for="username">用户名</label>
            <el-input
              id="username"
              ref="usernameInputRef"
              v-model="form.username"
              name="username"
              placeholder="请输入用户名"
              autocomplete="username"
              :aria-invalid="invalidField === 'username'"
              :aria-describedby="invalidField === 'username' ? 'username-error' : undefined"
              @input="clearFeedback"
            >
              <template #prefix><UserRound :size="17" /></template>
            </el-input>
            <span v-if="invalidField === 'username'" id="username-error" class="field-error" role="alert">请输入用户名</span>
          </div>
          <div class="field">
            <label for="password">密码</label>
            <el-input
              id="password"
              ref="passwordInputRef"
              v-model="form.password"
              name="password"
              :type="passwordVisible ? 'text' : 'password'"
              placeholder="请输入登录密码"
              autocomplete="current-password"
              :aria-invalid="invalidField === 'password'"
              :aria-describedby="invalidField === 'password' ? 'password-error' : undefined"
              @input="clearFeedback"
            >
              <template #prefix><LockKeyhole :size="17" /></template>
              <template #suffix>
                <button
                  type="button"
                  class="toggle-password"
                  :aria-label="passwordVisible ? '隐藏密码' : '显示密码'"
                  @mousedown.prevent
                  @click="passwordVisible = !passwordVisible"
                >
                  <EyeOff v-if="passwordVisible" :size="17" />
                  <Eye v-else :size="17" />
                </button>
              </template>
            </el-input>
            <span v-if="invalidField === 'password'" id="password-error" class="field-error" role="alert">请输入登录密码</span>
          </div>
          <p v-if="errorMsg" role="alert" class="login-error">{{ errorMsg }}</p>
          <el-button ref="submitBtnRef" class="submit" type="primary" native-type="submit" :loading="submitting">
            {{ submitting ? '登录中…' : '登录' }}<ArrowRight v-if="!submitting" :size="17" />
          </el-button>
        </form>

        <details v-if="demoAccounts.length" class="demo">
          <summary>
            <KeyRound :size="15" />本地演示账号<ChevronDown class="chevron" :size="14" />
          </summary>
          <button
            v-for="acc in demoAccounts"
            :key="acc.username"
            type="button"
            class="demo-row"
            :class="{ active: filledAccount === acc.username }"
            :disabled="submitting"
            @click="fillAccount(acc.username, acc.password)"
          >
            <span>{{ acc.role }}</span>
            <Check v-if="filledAccount === acc.username" :size="14" />
            {{ filledAccount === acc.username ? '已填入' : '填入' }} {{ acc.username }}
          </button>
        </details>
        <p v-else class="login-help">如需开通账号或重置密码，请联系平台管理员</p>
      </section>
    </div>
  </main>
</template>

<style scoped>
.login-page {
  display: grid;
  place-items: center;
  min-height: 100dvh;
  padding: 32px clamp(24px, 5vw, 80px);
  background:
    radial-gradient(ellipse at 4% 8%, #d3e5ff, transparent 54%),
    radial-gradient(ellipse at 95% 96%, #dedfff, transparent 55%),
    #f1f6ff;
}

.login-panel {
  display: grid;
  grid-template-columns: 48% 1fr;
  width: min(100%, clamp(980px, 76vw, 1080px));
  min-height: clamp(540px, 62vh, 600px);
  overflow: clip;
  background: var(--bg-surface);
  border-radius: 22px;
  box-shadow: 0 28px 85px rgb(36 69 149 / 14%), 0 3px 12px rgb(36 69 149 / 5%);
}

.intro {
  position: relative;
  padding: clamp(34px, 5vh, 50px) clamp(28px, 3.8vw, 56px);
  color: white;
  background:
    radial-gradient(ellipse at 2% 105%, #53c9ff, transparent 40%),
    radial-gradient(ellipse at 100% 99%, #7665fa, transparent 54%),
    linear-gradient(135deg, #1247d0, var(--primary) 55%, #244ac5);
}
.intro::before {
  content: '';
  position: absolute;
  inset: 0;
  background-image:
    linear-gradient(to right, rgb(255 255 255 / 8%) 1px, transparent 1px),
    linear-gradient(rgb(255 255 255 / 8%) 1px, transparent 1px);
  background-size: 44px 44px;
  mask-image: linear-gradient(155deg, transparent 20%, black 78%);
}
.brand {
  display: flex;
  align-items: center;
  gap: 13px;
  line-height: 1.3;
}
.brand img {
  width: 48px;
  padding: 7px;
  border-radius: 13px;
  background: white;
}
.brand-name { display: flex; align-items: center; gap: 10px; font-size: 17px; font-weight: 550; }
.brand-name strong { font-size: 23px; font-weight: 750; }
.brand-full { margin-top: 2px; font-size: 13px; letter-spacing: .05em; color: #e2eeff; }
.tagline {
  margin: clamp(40px, 8vh, 84px) 0 0;
  font-size: clamp(27px, 2.65vw, 37px);
  line-height: 1.4;
  font-weight: 650;
  letter-spacing: .025em;
}
.description {
  margin: 14px 0 0;
  font-size: clamp(14px, 1.2vw, 16px);
  line-height: 1.85;
  color: #f0f6ff;
}
.workflow { position: absolute; inset: auto 0 0; height: 46%; }
.workflow svg { display: block; width: 100%; height: 100%; color: #e0f8ff; }
.workflow ol { margin: 0; padding: 0; list-style: none; }
.workflow li {
  position: absolute;
  padding-bottom: 22px;
  transform: translate(-50%, -100%);
  font-size: 14px;
  font-weight: 500;
  white-space: nowrap;
}
.workflow li::after {
  content: '';
  position: absolute;
  left: 50%;
  bottom: 0;
  transform: translate(-50%, 50%);
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: white;
  box-shadow: 0 0 0 6px rgb(255 255 255 / 22%), 0 0 0 7px rgb(255 255 255 / 32%);
}
/* 对齐 480 × 260 路径的三个节点，文字和圆点不跟随曲线变形。 */
.workflow li:nth-child(1) { left: calc(80 / 480 * 100%); top: calc(140 / 260 * 100%); }
.workflow li:nth-child(2) { left: calc(240 / 480 * 100%); top: calc(105 / 260 * 100%); }
.workflow li:nth-child(3) { left: calc(400 / 480 * 100%); top: calc(54 / 260 * 100%); }

.login-area {
  width: min(100% - 64px, 364px);
  place-self: center;
  padding: 24px 0;
}
h1 { margin: 0; color: var(--text-strong); font-size: 30px; line-height: 1.4; }
.subtitle { margin: 6px 0 32px; color: var(--text-muted); font-size: 15px; }
.field { position: relative; margin-bottom: 24px; }
.field label { display: block; margin-bottom: 8px; color: var(--text-strong); font-weight: 550; }
.field :deep(.el-input__wrapper) {
  height: 46px;
  padding: 0 14px;
  border-radius: 8px;
  --el-input-icon-color: var(--text-subtle);
}
.field :deep(.el-input__wrapper.is-focus) {
  box-shadow: 0 0 0 1px var(--primary) inset, 0 0 0 3px var(--primary-soft);
  --el-input-icon-color: var(--primary);
}
.field :deep(.el-input__wrapper:has([aria-invalid="true"])) {
  box-shadow: 0 0 0 1px var(--danger) inset, 0 0 0 3px var(--danger-soft);
}
.field-error, .login-error { font-size: 13px; color: var(--danger); }
.field-error { position: absolute; top: 100%; left: 0; padding-top: 2px; }
.login-error { margin: -12px 0 12px; overflow-wrap: anywhere; }
.toggle-password {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  margin-right: -8px;
  background: transparent;
  color: var(--text-subtle);
  border: none;
  border-radius: var(--radius-md);
  cursor: pointer;
}
.toggle-password:hover { color: var(--primary); background: var(--primary-soft); }
.submit {
  width: 100%;
  height: 46px;
  margin-top: 6px;
  border-radius: 8px;
  font-size: 16px;
  font-weight: 550;
  box-shadow: 0 5px 14px rgb(34 92 230 / 16%);
}
.submit svg { margin-left: 10px; }
.login-help, .demo { margin: 24px 0 0; color: var(--text-muted); text-align: center; font-size: 13px; }
.demo summary, .demo-row {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  cursor: pointer;
}
.demo summary { width: fit-content; margin: auto; line-height: 26px; }
.demo summary::-webkit-details-marker { display: none; }
.demo summary:hover { color: var(--primary); }
.demo[open] .chevron { transform: rotate(180deg); }
.demo-row {
  margin-top: 6px;
  width: 100%;
  padding: 9px 12px;
  font: inherit;
  color: var(--primary);
  background: var(--bg-subtle);
  border: none;
  border-radius: var(--radius-md);
}
.demo-row span { margin-right: auto; color: var(--text-muted); }
.demo-row:hover, .demo-row.active { background: var(--primary-soft); }

@media (max-height: 630px) {
  .login-page { padding-block: 16px; }
  .login-panel { min-height: 500px; }
  .tagline { margin-top: 40px; }
}
@media (max-width: 760px) {
  .login-panel { grid-template-columns: 1fr; max-width: 480px; min-height: auto; }
  .intro { padding: 24px 32px; }
  .tagline { margin-top: 20px; font-size: 22px; }
  .description, .workflow { display: none; }
  .login-area { padding-block: 36px; }
}
</style>

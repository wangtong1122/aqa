<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { ButtonInstance, InputInstance } from 'element-plus'
import { Right, Check, Key, Lock, User } from '@element-plus/icons-vue'
import { useAppStore } from '@/stores/app'

const router = useRouter()
const route = useRoute()
const store = useAppStore()

const form = reactive({
  username: '',
  password: '',
})
const submitting = ref(false)
const errorMsg = ref('')
const filledAccount = ref('')
const usernameInputRef = ref<InputInstance | null>(null)
const passwordInputRef = ref<InputInstance | null>(null)
const submitBtnRef = ref<ButtonInstance | null>(null)

const demoAccounts = import.meta.env.DEV ? [
  { username: 'admin', password: 'Admin@123456', role: '平台管理员（全项目权限）' },
  { username: 'qa_wang', password: 'Qa@123456', role: '质量工程师（读写权限）' },
] : []

watch(
  () => [form.username, form.password],
  () => {
    if (errorMsg.value) errorMsg.value = ''
  }
)

function fillAccount(username: string, password: string) {
  form.username = username
  form.password = password
  errorMsg.value = ''
  filledAccount.value = username
  submitBtnRef.value?.ref?.focus()
}

async function handleLogin() {
  if (submitting.value) return
  errorMsg.value = ''
  if (!form.username.trim()) {
    errorMsg.value = '请输入用户名'
    usernameInputRef.value?.focus()
    return
  }
  if (!form.password) {
    errorMsg.value = '请输入登录密码'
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
  <div class="login-page">
    <div class="login-brand"><img src="@/assets/mint/mark.webp" alt="" />AQA 智测平台</div>
    <img class="welcome" src="@/assets/mint/welcome.webp" alt="" />
    <div class="login-card">
      <h1>欢迎回来</h1>
      <p>登录 AQA 智测平台</p>
      <el-form label-position="top" @submit.prevent="handleLogin">
        <el-form-item label="用户名">
          <el-input
            ref="usernameInputRef"
            v-model="form.username"
            size="large"
            :prefix-icon="User"
            placeholder="请输入用户名"
            autocomplete="username"
          />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            ref="passwordInputRef"
            v-model="form.password"
            size="large"
            type="password"
            show-password
            :prefix-icon="Lock"
            placeholder="请输入登录密码"
            autocomplete="current-password"
          />
        </el-form-item>

        <div v-if="errorMsg" role="alert" aria-live="polite" class="callout-box callout-danger" style="margin-bottom: 14px">
          {{ errorMsg }}
        </div>

        <el-button
          ref="submitBtnRef"
          type="primary"
          size="large"
          native-type="submit"
          :loading="submitting"
          style="width: 100%"
        >
          登录控制台 <el-icon class="el-icon--right"><Right /></el-icon>
        </el-button>
      </el-form>

      <details v-if="demoAccounts.length" class="hint-card">
        <summary class="hint-head">
          <el-icon><Key /></el-icon>
          <span>本地演示账号（点击快速填充）</span>
          <span v-if="filledAccount" class="hint-filled">
            <el-icon><Check /></el-icon> 已填入，可直接登录
          </span>
        </summary>
        <div class="hint-list">
          <button
            v-for="acc in demoAccounts"
            :key="acc.username"
            type="button"
            class="hint-row"
            :class="{ active: filledAccount === acc.username }"
            @click="fillAccount(acc.username, acc.password)"
          >
            <div class="hint-cred mono">{{ acc.username }} / {{ acc.password }}</div>
            <div class="hint-role">{{ acc.role }}</div>
          </button>
        </div>
      </details>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100dvh;
  display: grid;
  grid-template-columns: minmax(0, 1.23fr) minmax(380px, 1fr);
  padding: 116px 4vw 64px;
  gap: 4vw;
  align-items: center;
  background: var(--primary-soft) url('@/assets/mint/hills.webp') center bottom / cover no-repeat;
}
.login-brand {
  position: absolute;
  left: 4vw;
  top: 4vh;
  display: flex;
  align-items: center;
  gap: 14px;
  font-weight: 750;
  font-size: clamp(21px,2.45vw,40px);
  color: var(--text-strong);
}
.login-brand img { width: 1.8em; }
.welcome { width: 100%; max-height: 80vh; object-fit: contain; }
.login-card {
  width: 100%;
  max-width: 640px;
  padding: clamp(36px,4vw,68px) clamp(32px,3.6vw,60px);
  background: var(--bg-surface);
  border-radius: 30px;
  box-shadow: var(--shadow-md);
}
h1 { font-size: clamp(38px,3.25vw,54px); margin: 0; color: var(--text-strong); }
p { font-size: 18px; margin: 6px 0 36px; color: var(--text-muted); }
.login-card :deep(.el-form-item) { margin-bottom: 24px; }
.login-card :deep(.el-form-item__label) { font-size: 16px; font-weight: 600; }
.login-card :deep(.el-input__wrapper) { min-height: clamp(52px,4.2vw,68px); font-size: 17px; border-radius: 13px; }
.login-card :deep(.el-input__icon) { font-size: 20px; }
.login-card .el-button { height: clamp(54px,4.3vw,70px); margin-top: 14px; font-size: 21px; border-radius: 13px; }
.hint-head { cursor: pointer; color: var(--text-muted); font-size: 13px; margin-top: 20px; text-align: center; }
.hint-list { margin-top: 10px; }
@media (max-width: 820px) {
  .login-page { grid-template-columns: minmax(0, 1fr); justify-items: center; gap: 0; align-content: center; padding: 72px 16px 20px; }
  .login-brand { top: 16px; }
  .welcome { width: min(46vw,23vh); }
  .login-card { padding: 24px; max-width: 500px; border-radius: var(--radius-lg); }
  h1 { font-size: 26px; }
  p { margin-bottom: 20px; font-size: 15px; }
  .login-card :deep(.el-form-item) { margin-bottom: 14px; }
  .login-card :deep(.el-input__wrapper), .login-card .el-button { min-height: 46px; height: 46px; }
  .hint-row { flex-wrap: wrap; }
}

.hint-filled {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--success);
  font-weight: 500;
}

.hint-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.hint-row {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-subtle);
  background: var(--bg-surface);
  cursor: pointer;
  text-align: left;
  transition:
    border-color var(--transition-fast),
    background-color var(--transition-fast);
}

.hint-row:hover,
.hint-row.active {
  border-color: var(--primary-border);
  background: var(--primary-soft);
}

.hint-cred {
  font-weight: 600;
  color: var(--text-strong);
}

.hint-role {
  font-size: 12px;
  color: var(--text-muted);
}
</style>

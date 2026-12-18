<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import type { ButtonInstance, InputInstance } from 'element-plus'
import { Box, Check, Key, Lock, User } from '@element-plus/icons-vue'
import { useAppStore } from '@/stores/app'

const router = useRouter()
const route = useRoute()
const store = useAppStore()

const form = reactive({
  username: 'admin',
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
    <div class="login-card panel">
      <div class="login-brand">
        <div class="login-mark">
          <el-icon :size="22"><Box /></el-icon>
        </div>
        <div>
          <h1 class="login-title">AQA 智测平台</h1>
          <p class="login-sub">需求解析 · AI 生成与评审用例 · 自动化回归 · 缺陷追踪</p>
        </div>
      </div>

      <el-form label-position="top" @submit.prevent="handleLogin">
        <el-form-item label="用户名">
          <el-input
            ref="usernameInputRef"
            v-model="form.username"
            size="large"
            :prefix-icon="User"
            placeholder="请输入账号名"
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
          登录控制台
        </el-button>
      </el-form>

      <div v-if="demoAccounts.length" class="hint-card">
        <div class="hint-head">
          <el-icon><Key /></el-icon>
          <span>本地演示账号（点击快速填充）</span>
          <span v-if="filledAccount" class="hint-filled">
            <el-icon><Check /></el-icon> 已填入，可直接登录
          </span>
        </div>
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
      </div>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background-color: var(--bg-canvas);
  background-image: radial-gradient(#d0d5dd 1px, transparent 1px);
  background-size: 22px 22px;
}

.login-card {
  width: 100%;
  max-width: 440px;
  padding: 28px 30px;
  box-shadow: var(--shadow-md);
}

.login-brand {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 22px;
}

.login-mark {
  width: 42px;
  height: 42px;
  border-radius: var(--radius-lg);
  background: var(--primary);
  color: #ffffff;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.login-title {
  margin: 0;
  font-size: 19px;
  font-weight: 600;
  color: var(--text-strong);
}

.login-sub {
  margin: 3px 0 0;
  font-size: 12px;
  color: var(--text-muted);
}

.hint-card {
  margin-top: 20px;
  padding: 12px 14px;
  background: var(--bg-hover);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.hint-head {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-strong);
  margin-bottom: 8px;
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

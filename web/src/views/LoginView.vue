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
.login-page { display: grid; min-height: 100dvh; padding: 84px 24px; place-items: center; background: var(--bg-subtle); }
.login-brand { display: flex; position: absolute; left: 32px; top: 24px; gap: 9px; align-items: center; font-size: 18px; font-weight: 650; }
.login-brand img { width: 28px; }
.login-card { width: min(100%, 420px); padding: 36px; background: var(--bg-surface); border-radius: 12px; border: 1px solid var(--border); box-shadow: var(--shadow-sm); }
h1 { font-size: 26px; margin: 0; color: var(--text-strong); }
p { font-size: 14px; margin: 4px 0 24px; color: var(--text-muted); }
.login-card .el-button { margin-top: 6px; }
.hint-head { cursor: pointer; color: var(--text-muted); font-size: 13px; margin-top: 20px; text-align: center; }
.hint-list { margin-top: 10px; }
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

<script setup lang="ts">
import { computed } from 'vue'
import { InfoFilled } from '@element-plus/icons-vue'
import type { AuthConfigDto, AuthStrategy } from '@/types/api'
import { AUTH_STRATEGY_OPTIONS } from '@/utils/labels'

const props = defineProps<{
  modelValue: AuthConfigDto
  compact?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', val: AuthConfigDto): void
}>()

const manualOptions = AUTH_STRATEGY_OPTIONS.filter((o) => o.value !== 'ai_auto')

const isAiAuto = computed<boolean>({
  get: () => !props.modelValue.strategy || props.modelValue.strategy === 'ai_auto',
  set: (useAi) => {
    if (useAi) {
      emit('update:modelValue', {
        strategy: 'ai_auto',
        plugin: null,
        options: {
          login_hint: optStr('login_hint'),
          login_url: optStr('login_url'),
        },
      })
    } else {
      strategy.value = 'phone_sms'
    }
  },
})

const strategy = computed<AuthStrategy>({
  get: () => props.modelValue.strategy || 'ai_auto',
  set: (val) => {
    const defaults: Record<string, Record<string, unknown>> = {
      ai_auto: {
        login_hint: '',
        login_url: '',
      },
      phone_test_mode: {
        login_path: '/api/test/login',
        phone_field: 'phone',
        mode_field: 'loginMode',
        mode_value: 'test',
        test_mode_text: '测试模式',
        token_jsonpath: '$.data.token',
      },
      phone_sms: {
        login_path: '/api/auth/sms-login',
        phone_field: 'phone',
        code_field: 'code',
        fixed_sms_code: '123456',
        encrypt_mode: 'none',
        token_jsonpath: '$.data.token',
      },
      static_token: {
        header_name: 'Authorization',
        scheme: 'Bearer ',
        local_storage_key: '',
      },
      custom_plugin: {
        login_path: '',
      },
    }
    emit('update:modelValue', {
      strategy: val,
      plugin: val === 'custom_plugin' ? props.modelValue.plugin || 'config/projects/demo/auth.py' : null,
      options: { ...(defaults[val] || {}), ...(props.modelValue.strategy === val ? props.modelValue.options : {}) },
    })
  },
})

const currentDesc = computed(() => {
  return AUTH_STRATEGY_OPTIONS.find((item) => item.value === strategy.value)?.desc || ''
})

function optStr(key: string, fallback = ''): string {
  const val = props.modelValue.options?.[key]
  return val === undefined || val === null ? fallback : String(val)
}

function setOpt(key: string, value: string): void {
  const nextOptions = { ...(props.modelValue.options || {}) }
  // 空值通常表示恢复默认配置。scheme 允许显式留空，表示请求头中不加认证前缀。
  if (value === '' && key !== 'scheme') {
    delete nextOptions[key]
  } else {
    nextOptions[key] = value
  }
  emit('update:modelValue', {
    ...props.modelValue,
    options: nextOptions,
  })
}

function setPlugin(value: string): void {
  emit('update:modelValue', {
    ...props.modelValue,
    plugin: value,
  })
}
</script>

<template>
  <div class="auth-strategy-box" :class="{ 'is-compact': compact }">
    <div class="mode-switch-row">
      <el-radio-group v-model="isAiAuto" aria-label="登录配置方式">
        <el-radio-button :value="true">AI 自动登录</el-radio-button>
        <el-radio-button :value="false">手动配置接口</el-radio-button>
      </el-radio-group>
    </div>

    <!-- 默认模式：AI 自动看页面登录（零硬编码） -->
    <template v-if="isAiAuto">
      <div class="ai-auto-tip">
        <el-icon style="margin-top: 2px; flex-shrink: 0; color: var(--primary)"><InfoFilled /></el-icon>
        <div>
          在「测试账号」中填写手机号或用户名，以及密码或固定验证码，AI 会自动在页面上登录。只测接口时可直接填写 Token。无需配置登录接口、加密方式或密钥。
        </div>
      </div>
      <div class="two-col">
        <el-form-item label="登录补充说明（可选）">
          <el-input
            :model-value="optStr('login_hint')"
            placeholder="例如：先点「测试模式」，再输入手机号直接登录"
            @update:model-value="setOpt('login_hint', $event)"
          />
        </el-form-item>
        <el-form-item label="登录页路径（可选）">
          <el-input
            :model-value="optStr('login_url')"
            placeholder="留空打开首页，如 /login"
            @update:model-value="setOpt('login_url', $event)"
          />
        </el-form-item>
      </div>
    </template>

    <!-- 高级模式：手动配置固定接口参数 -->
    <template v-else>
      <el-form-item label="手动登录方式">
        <el-select v-model="strategy" style="width: 100%" placeholder="请选择手动登录方式">
          <el-option v-for="item in manualOptions" :key="item.value" :label="item.label" :value="item.value" />
        </el-select>
        <div v-if="currentDesc" class="strategy-hint">{{ currentDesc }}</div>
      </el-form-item>

      <!-- 策略 1：测试模式手机号直登 -->
      <template v-if="strategy === 'phone_test_mode'">
        <div class="two-col">
          <el-form-item label="接口登录路径">
            <el-input
              :model-value="optStr('login_path')"
              placeholder="/api/test/login"
              @update:model-value="setOpt('login_path', $event)"
            />
          </el-form-item>
          <el-form-item label="测试模式文案">
            <el-input
              :model-value="optStr('test_mode_text', '测试模式')"
              placeholder="测试模式"
              @update:model-value="setOpt('test_mode_text', $event)"
            />
          </el-form-item>
          <el-form-item label="手机号字段名">
            <el-input
              :model-value="optStr('phone_field', 'phone')"
              placeholder="phone"
              @update:model-value="setOpt('phone_field', $event)"
            />
          </el-form-item>
          <el-form-item label="模式字段名">
            <el-input
              :model-value="optStr('mode_field', 'loginMode')"
              placeholder="loginMode"
              @update:model-value="setOpt('mode_field', $event)"
            />
          </el-form-item>
          <el-form-item label="模式字段值">
            <el-input
              :model-value="optStr('mode_value', 'test')"
              placeholder="test"
              @update:model-value="setOpt('mode_value', $event)"
            />
          </el-form-item>
          <el-form-item label="返回 Token 取值路径">
            <el-input
              :model-value="optStr('token_jsonpath')"
              placeholder="例如 $.data.token"
              @update:model-value="setOpt('token_jsonpath', $event)"
            />
          </el-form-item>
        </div>
      </template>

      <!-- 策略 2：手机号 + 固定验证码 -->
      <template v-else-if="strategy === 'phone_sms'">
        <div class="two-col">
          <el-form-item label="登录接口路径">
            <el-input
              :model-value="optStr('login_path')"
              placeholder="/api/auth/sms-login"
              @update:model-value="setOpt('login_path', $event)"
            />
          </el-form-item>
          <el-form-item label="固定测试验证码">
            <el-input
              :model-value="optStr('fixed_sms_code', '123456')"
              placeholder="123456"
              @update:model-value="setOpt('fixed_sms_code', $event)"
            />
          </el-form-item>
          <el-form-item label="传输加密方式">
            <el-select
              :model-value="optStr('encrypt_mode', 'none')"
              style="width: 100%"
              @update:model-value="setOpt('encrypt_mode', $event)"
            >
              <el-option label="明文传输" value="none" />
              <el-option label="AES-ECB 加密传输" value="aes_ecb" />
            </el-select>
          </el-form-item>
          <el-form-item v-if="optStr('encrypt_mode') === 'aes_ecb'" label="加密密钥变量名">
            <el-input
              :model-value="optStr('aes_key_env')"
              placeholder="例如 FINOPS_AES_KEY"
              @update:model-value="setOpt('aes_key_env', $event)"
            />
          </el-form-item>
          <el-form-item label="返回 Token 取值路径">
            <el-input
              :model-value="optStr('token_jsonpath', '$.data.token')"
              placeholder="例如 $.data.token"
              @update:model-value="setOpt('token_jsonpath', $event)"
            />
          </el-form-item>
          <el-form-item label="手机号 / 验证码字段">
            <div style="display: flex; gap: 8px; width: 100%">
              <el-input
                :model-value="optStr('phone_field', 'phone')"
                placeholder="phone"
                @update:model-value="setOpt('phone_field', $event)"
              />
              <el-input
                :model-value="optStr('code_field', 'code')"
                placeholder="code"
                @update:model-value="setOpt('code_field', $event)"
              />
            </div>
          </el-form-item>
        </div>
      </template>

      <!-- 策略 3：固定 Token -->
      <template v-else-if="strategy === 'static_token'">
        <div class="two-col">
          <el-form-item label="请求头名称">
            <el-input
              :model-value="optStr('header_name', 'Authorization')"
              placeholder="Authorization"
              @update:model-value="setOpt('header_name', $event)"
            />
          </el-form-item>
          <el-form-item label="令牌前缀（如 Bearer ）">
            <el-input
              :model-value="optStr('scheme', 'Bearer ')"
              placeholder="Bearer "
              @update:model-value="setOpt('scheme', $event)"
            />
          </el-form-item>
          <el-form-item label="浏览器缓存键名（可选）">
            <el-input
              :model-value="optStr('local_storage_key')"
              placeholder="如 access_token，用于自动登录页面"
              @update:model-value="setOpt('local_storage_key', $event)"
            />
          </el-form-item>
        </div>
      </template>

      <!-- 策略 4：自定义登录脚本 -->
      <template v-else-if="strategy === 'custom_plugin'">
        <el-form-item label="自定义登录脚本路径">
          <el-input
            :model-value="modelValue.plugin || ''"
            placeholder="例如 custom_auth/login.py"
            @update:model-value="setPlugin($event)"
          />
        </el-form-item>
        <div class="two-col">
          <el-form-item label="登录接口路径">
            <el-input
              :model-value="optStr('login_path')"
              placeholder="/company-api/anonymous/pc/login"
              @update:model-value="setOpt('login_path', $event)"
            />
          </el-form-item>
          <el-form-item label="企业/租户预查询路径">
            <el-input
              :model-value="optStr('company_info_path')"
              placeholder="/company-api/anonymous/pc/getCompanyInfo"
              @update:model-value="setOpt('company_info_path', $event)"
            />
          </el-form-item>
          <el-form-item label="加密密钥变量名">
            <el-input
              :model-value="optStr('aes_key_env')"
              placeholder="例如 FINOPS_AES_KEY"
              @update:model-value="setOpt('aes_key_env', $event)"
            />
          </el-form-item>
        </div>
      </template>
    </template>
  </div>
</template>

<style scoped>
.auth-strategy-box {
  width: 100%;
  padding: 14px 16px 4px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-subtle);
}

.auth-strategy-box.is-compact {
  padding: 12px 12px 2px;
}

.mode-switch-row {
  margin-bottom: 12px;
}

.ai-auto-tip {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 9px 12px;
  margin-bottom: 12px;
  border-radius: var(--radius-sm);
  background: var(--primary-soft);
  color: var(--text-strong);
  font-size: 12px;
  line-height: 1.5;
}

.strategy-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
}

.auth-strategy-box .el-form-item { margin-bottom: 14px; }
.mode-switch-row .el-radio-group { display: inline-flex; flex-wrap: nowrap; }
.mode-switch-row :deep(.el-radio-button__inner) { padding: 9px 12px; font-size: 13px; }
@media (max-width: 600px) {
  .auth-strategy-box { padding-inline: 12px; }
  .mode-switch-row :deep(.el-radio-button__inner) { padding-inline: 7px; }
}
</style>

<script setup lang="ts">
import { computed } from 'vue'
import type { AuthConfigDto, AuthStrategy } from '@/types/api'
import { AUTH_STRATEGY_OPTIONS } from '@/utils/labels'

const props = defineProps<{
  modelValue: AuthConfigDto
  compact?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', val: AuthConfigDto): void
}>()

const strategy = computed<AuthStrategy>({
  get: () => props.modelValue.strategy || 'phone_sms',
  set: (val) => {
    const defaults: Record<string, Record<string, unknown>> = {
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
      plugin: val === 'custom_plugin' ? props.modelValue.plugin || 'config/projects/finops/auth.py' : null,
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
    <el-form-item label="认证策略">
      <el-select v-model="strategy" style="width: 100%" placeholder="请选择认证策略">
        <el-option v-for="item in AUTH_STRATEGY_OPTIONS" :key="item.value" :label="item.label" :value="item.value" />
      </el-select>
      <div v-if="currentDesc" class="strategy-hint">{{ currentDesc }}</div>
    </el-form-item>

    <!-- 策略 1：全媒体测试模式 -->
    <template v-if="strategy === 'phone_test_mode'">
      <div class="field-grid">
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
        <el-form-item label="Token JSONPath">
          <el-input
            :model-value="optStr('token_jsonpath')"
            placeholder="$.data.token"
            @update:model-value="setOpt('token_jsonpath', $event)"
          />
        </el-form-item>
      </div>
    </template>

    <!-- 策略 2：手机号 + 固定验证码 -->
    <template v-else-if="strategy === 'phone_sms'">
      <div class="field-grid">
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
            <el-option label="明文传输 (none)" value="none" />
            <el-option label="AES-ECB Base64 (aes_ecb)" value="aes_ecb" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="optStr('encrypt_mode') === 'aes_ecb'" label="AES 密钥环境变量">
          <el-input
            :model-value="optStr('aes_key_env')"
            placeholder="例如 FINOPS_AES_KEY"
            @update:model-value="setOpt('aes_key_env', $event)"
          />
        </el-form-item>
        <el-form-item label="Token JSONPath">
          <el-input
            :model-value="optStr('token_jsonpath', '$.data.token')"
            placeholder="$.data.token"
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

    <!-- 策略 3：静态 Authorization Token -->
    <template v-else-if="strategy === 'static_token'">
      <div class="field-grid">
        <el-form-item label="请求头名称">
          <el-input
            :model-value="optStr('header_name', 'Authorization')"
            placeholder="Authorization"
            @update:model-value="setOpt('header_name', $event)"
          />
        </el-form-item>
        <el-form-item label="凭证前缀 (Scheme)">
          <el-input
            :model-value="optStr('scheme', 'Bearer ')"
            placeholder="Bearer "
            @update:model-value="setOpt('scheme', $event)"
          />
        </el-form-item>
        <el-form-item label="页面 LocalStorage 键名">
          <el-input
            :model-value="optStr('local_storage_key')"
            placeholder="可选，如 access_token（用于页面注入）"
            @update:model-value="setOpt('local_storage_key', $event)"
          />
        </el-form-item>
      </div>
    </template>

    <!-- 策略 4：自定义 Python 鉴权插件 -->
    <template v-else-if="strategy === 'custom_plugin'">
      <el-form-item label="插件文件路径">
        <el-input
          :model-value="modelValue.plugin || ''"
          placeholder="例如 config/projects/finops/auth.py"
          @update:model-value="setPlugin($event)"
        />
      </el-form-item>
      <div class="field-grid">
        <el-form-item label="登录接口路径 (login_path)">
          <el-input
            :model-value="optStr('login_path')"
            placeholder="/company-api/anonymous/pc/login"
            @update:model-value="setOpt('login_path', $event)"
          />
        </el-form-item>
        <el-form-item label="握手/租户路径 (company_info_path)">
          <el-input
            :model-value="optStr('company_info_path')"
            placeholder="/company-api/anonymous/pc/getCompanyInfo"
            @update:model-value="setOpt('company_info_path', $event)"
          />
        </el-form-item>
        <el-form-item label="密钥环境变量 (aes_key_env)">
          <el-input
            :model-value="optStr('aes_key_env')"
            placeholder="例如 FINOPS_AES_KEY"
            @update:model-value="setOpt('aes_key_env', $event)"
          />
        </el-form-item>
      </div>
    </template>
  </div>
</template>

<style scoped>
.auth-strategy-box {
  padding: 14px 16px 4px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: #fafbfd;
}

.auth-strategy-box.is-compact {
  padding: 12px 12px 2px;
}

.strategy-hint {
  margin-top: 4px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.45;
}

.field-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
}

@media (max-width: 760px) {
  .field-grid {
    grid-template-columns: 1fr;
  }
}
</style>

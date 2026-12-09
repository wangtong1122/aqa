/**
 * @fileoverview AQA 管理控制台 Vue 3 应用入口
 * Application Entrypoint for AQA Console Web (`@aqa/console-web`).
 *
 * 初始化顺序：
 * 1. 加载 Element Plus 基础样式与平台自定义设计令牌 (`@/styles/tokens.css`)；
 * 2. 注册 Pinia 状态管理与 Vue Router 10 模块路由表；
 * 3. 配置 Element Plus 简体中文语言包并挂载至 `#app` 容器。
 */

import { createApp } from 'vue';
import { createPinia } from 'pinia';
import ElementPlus from 'element-plus';
import zhCn from 'element-plus/es/locale/lang/zh-cn';
import 'element-plus/dist/index.css';
import '@/styles/tokens.css';
import App from './App.vue';
import { router } from './router';

// 创建并挂载 Vue 3 应用实例
const app = createApp(App);
app.use(createPinia());
app.use(router);
app.use(ElementPlus, { locale: zhCn });
app.mount('#app');

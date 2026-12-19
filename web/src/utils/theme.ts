// ECharts 在 canvas 上绘制，需读取计算后的实际颜色值。
export function chartColor(name: string) {
  return getComputedStyle(document.documentElement).getPropertyValue('--' + name).trim()
}

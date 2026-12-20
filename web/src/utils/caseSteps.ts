// 列表预览和保存共用分行规则，长句中的标点、接口参数都保留在原步骤里。
export function caseLines(text: string): string[] {
  return text.split('\n').map(line => line.trim()).filter(Boolean)
}

// 只标出可识别的技术片段，保留原文，不把用例内容当作 HTML 或链接执行。
const technicalToken = /(https?:\/\/[^\s，。；、）]+|\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+\/[\w./:?&=%{}+#~-]*|#[a-zA-Z_][\w-]*)/g

export function stepParts(line: string) {
  return line.split(technicalToken).map((text, index) => ({ text, code: index % 2 === 1 }))
}

import { Suspense, type ReactNode } from "react";

import { WorkspaceShell } from "@/components/workspace/WorkspaceShell";

/**
 * `(workspace)` 路由组共享布局：承载 10 项一级导航骨架（7 业务项 + 3 管理项）。
 * 括号目录不出现在 URL 中（Next.js route group），因此
 * `app/app/(workspace)/workbench/page.tsx` 对应的真实路径是 `/workbench`。
 */
export default function WorkspaceLayout({ children }: { children: ReactNode }) {
  return <Suspense fallback={<div className="p-6 text-sm text-slate-500">正在加载工作区…</div>}><WorkspaceShell>{children}</WorkspaceShell></Suspense>;
}

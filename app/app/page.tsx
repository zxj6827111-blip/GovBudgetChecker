import { redirect } from "next/navigation";

/**
 * 根路由重定向到正式版工作台总览 /workbench；
 * 单任务复核仍由 /task/[job_id] 承载，新版 /review 保持下线。
 */
export default function RootPage() {
  redirect("/workbench");
}

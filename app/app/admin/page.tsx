import { redirect } from "next/navigation";

// 旧入口：直接指向系统设置页，不再经过根路由重定向（避免丢失 page 参数）。
export default function DeprecatedAdminPage() {
  redirect("/settings");
}

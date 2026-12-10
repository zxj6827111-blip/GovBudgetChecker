import { redirect } from "next/navigation";

/**
 * 旧版任务复核页恢复后，根路由回到旧版入口；新版 /workbench 已下线。
 */
export default function RootPage() {
  redirect("/viewer/gbc-ui-demo");
}

import { NextRequest, NextResponse } from "next/server";
import { SESSION_COOKIE_NAME } from "@/lib/session";

const PUBLIC_API_PATHS = new Set([
  "/api/auth/login",
  "/api/auth/me",
  "/api/health",
]);

function buildSecurityHeaders(): Record<string, string> {
  const isDevelopment = process.env.NODE_ENV !== "production";
  const scriptSrc = ["'self'", "'unsafe-inline'"];
  const connectSrc = ["'self'"];

  if (isDevelopment) {
    scriptSrc.push("'unsafe-eval'");
    connectSrc.push(
      "http://localhost:*",
      "http://127.0.0.1:*",
      "ws://localhost:*",
      "ws://127.0.0.1:*"
    );
  }

  return {
    "Content-Security-Policy": [
      "default-src 'self'",
      "object-src 'none'",
      `script-src ${scriptSrc.join(" ")}`,
      "style-src 'self' 'unsafe-inline'",
      "img-src 'self' data: blob:",
      "font-src 'self' data:",
      `connect-src ${connectSrc.join(" ")}`,
      "frame-ancestors 'self'",
      "base-uri 'self'",
      "form-action 'self'",
    ].join("; "),
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    // HSTS（缺口 B-08 前端侧缺失的一项）：只在生产构建下发。
    // 本地 http 开发下发 HSTS 会让浏览器把 localhost 记成强制 HTTPS，
    // 之后所有本地端口都得手动清 HSTS 缓存才能再用 http。
    ...(isDevelopment
      ? {}
      : { "Strict-Transport-Security": "max-age=31536000; includeSubDomains" }),
  };
}

function withSecurityHeaders(response: NextResponse): NextResponse {
  for (const [name, value] of Object.entries(buildSecurityHeaders())) {
    response.headers.set(name, value);
  }
  return response;
}

function isE2EPathEnabled(): boolean {
  return (
    process.env.NODE_ENV !== "production" ||
    process.env.GBC_ENABLE_E2E_PAGES === "true"
  );
}

function isPublicPath(pathname: string): boolean {
  if (pathname === "/login") {
    return true;
  }
  if (pathname.startsWith("/_next")) {
    return true;
  }
  if (PUBLIC_API_PATHS.has(pathname)) {
    return true;
  }
  if (pathname.startsWith("/e2e") && isE2EPathEnabled()) {
    return true;
  }
  if (pathname === "/favicon.ico") {
    return true;
  }
  if (pathname === "/favicon.svg") {
    return true;
  }
  return false;
}

function requestOriginUrl(request: NextRequest): URL {
  const url = new URL(request.url);
  const host = request.headers.get("host");
  // Keep the public Host rather than Next's internal listening hostname.
  // Accept only an authority, never credentials, paths or a query string.
  if (host && /^(?:\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::\d{1,5})?$/i.test(host)) {
    url.host = host;
    // 反向代理下 Host 不带端口，但 request.url 仍带着本机监听端口，
    // 不清掉会跳成 https://域名:3000/login。
    if (!/:\d{1,5}$/.test(host)) {
      url.port = "";
    }
  }
  return url;
}

function safeDecodeSegment(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

export function middleware(request: NextRequest) {
  const { pathname, search } = request.nextUrl;

  // 旧单体 Demo（/viewer/gbc-ui-demo）及旧 PDF 预览路由（/viewer/<job_id>）已下线，
  // 统一由正式工作台路由承接，避免历史收藏链接或深链 404。
  if (pathname === "/viewer/gbc-ui-demo" || pathname === "/viewer/gbc-ui-demo/") {
    const targetUrl = requestOriginUrl(request);
    const demoPage = request.nextUrl.searchParams.get("page");
    targetUrl.search = "";
    if (demoPage === "archive") {
      targetUrl.pathname = "/archive";
    } else if (demoPage === "settings") {
      targetUrl.pathname = "/settings";
      const section = request.nextUrl.searchParams.get("section");
      if (section) {
        targetUrl.searchParams.set("section", section);
      }
    } else if (demoPage === "upload") {
      targetUrl.pathname = "/upload";
    } else {
      targetUrl.pathname = "/workbench";
    }
    return withSecurityHeaders(NextResponse.redirect(targetUrl));
  }

  const legacyViewerMatch = pathname.match(/^\/viewer\/([^/]+)\/?$/);
  if (legacyViewerMatch) {
    const targetUrl = requestOriginUrl(request);
    targetUrl.pathname = "/review";
    targetUrl.search = "";
    targetUrl.searchParams.set("job", safeDecodeSegment(legacyViewerMatch[1]));
    return withSecurityHeaders(NextResponse.redirect(targetUrl));
  }

  if (isPublicPath(pathname)) {
    return withSecurityHeaders(NextResponse.next());
  }

  const sessionToken = request.cookies.get(SESSION_COOKIE_NAME)?.value?.trim();
  if (sessionToken) {
    return withSecurityHeaders(NextResponse.next());
  }

  if (pathname.startsWith("/api")) {
    return withSecurityHeaders(
      NextResponse.json({ detail: "not logged in" }, { status: 401 })
    );
  }

  const loginUrl = requestOriginUrl(request);
  loginUrl.pathname = "/login";
  const nextPath = `${pathname}${search}`;
  if (nextPath && nextPath !== "/") {
    loginUrl.searchParams.set("next", nextPath);
  }

  return withSecurityHeaders(NextResponse.redirect(loginUrl));
}

export const config = {
  matcher: ["/:path*"],
};

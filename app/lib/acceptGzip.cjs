"use strict";

function wantsGzip(header) {
  const qualities = new Map();
  for (const coding of (header || "").toLowerCase().split(",")) {
    const [name, ...parameters] = coding.split(";").map((part) => part.trim());
    if (name !== "gzip" && name !== "*") continue;
    const quality = parameters.length === 0 ? 1 : Number(
      /^q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)$/.exec(parameters[0])?.[1] || 0,
    );
    // 显式 gzip 权重优先于通配符。重复声明中只要有 q=0 就尊重禁用。
    qualities.set(name, Math.min(qualities.get(name) ?? 1, quality));
  }
  return (qualities.get("gzip") ?? qualities.get("*") ?? 0) > 0;
}

module.exports = { wantsGzip };

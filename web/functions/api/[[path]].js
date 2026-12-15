export async function onRequest({ request, params }) {
  const rawPath = params && params.path;
  const pathParts = Array.isArray(rawPath)
    ? rawPath
    : String(rawPath || "").split("/");

  const safeParts = pathParts
    .map((part) => String(part || ""))
    .filter(Boolean);

  // This function is only an API pass-through. It must never be able to
  // proxy arbitrary hosts or escape the fixed Vercel API path.
  if (
    !safeParts.length ||
    safeParts.some((part) =>
      part === "." ||
      part === ".." ||
      part.includes("\\") ||
      !/^[A-Za-z0-9_.-]+$/.test(part)
    )
  ) {
    return new Response(JSON.stringify({ error: "Invalid API route." }), {
      status: 404,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      },
    });
  }

  const incomingUrl = new URL(request.url);
  const upstreamUrl = new URL(
    "https://lamar-trading-bot.vercel.app/api/" +
      safeParts.map((part) => encodeURIComponent(part)).join("/")
  );
  upstreamUrl.search = incomingUrl.search;

  try {
    // The browser calls its own Pages origin. This server-side fetch removes
    // the browser's cross-origin dependency while preserving method, body,
    // Authorization and Content-Type headers.
    const upstreamRequest = new Request(upstreamUrl.toString(), request);
    const upstreamResponse = await fetch(upstreamRequest);
    const headers = new Headers(upstreamResponse.headers);
    headers.set("Cache-Control", "no-store");
    headers.set("X-LM-API-Proxy", "cloudflare-pages");

    return new Response(upstreamResponse.body, {
      status: upstreamResponse.status,
      statusText: upstreamResponse.statusText,
      headers,
    });
  } catch (error) {
    console.error(
      "LM Analyzer API proxy upstream request failed:",
      error && error.message ? error.message : "Unknown upstream error"
    );

    return new Response(
      JSON.stringify({
        error: "LM Analyzer could not reach the account server. Please check your connection and retry.",
      }),
      {
        status: 502,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "no-store",
          "X-LM-API-Proxy": "cloudflare-pages",
        },
      }
    );
  }
}

export async function onRequest({ request, params }) {
  const rawPath = params && params.path;
  const pathParts = Array.isArray(rawPath) ? rawPath : [rawPath];
  const safeParts = pathParts
    .map((part) => String(part || ""))
    .filter(Boolean);

  if (!safeParts.length || safeParts.some((part) => part === "." || part === ".." || part.includes("\\"))) {
    return new Response(JSON.stringify({ error: "Invalid API route." }), {
      status: 404,
      headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
    });
  }

  const incomingUrl = new URL(request.url);
  const upstreamUrl = new URL(
    "https://lamar-trading-bot.vercel.app/api/" +
      safeParts.map((part) => encodeURIComponent(part)).join("/")
  );
  upstreamUrl.search = incomingUrl.search;

  try {
    // The browser talks to its own Pages origin; Cloudflare forwards the request
    // server-to-server so mobile browsers do not depend on cross-origin CORS.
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
    return new Response(
      JSON.stringify({
        error: "LM Analyzer could not reach the authentication server. Please check the connection and retry.",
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

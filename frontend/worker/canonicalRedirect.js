const canonical = 'https://school-store-live.colorbenz.workers.dev';

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const destination = new URL(url.pathname + url.search, canonical);
    const isNavigation = ['GET', 'HEAD'].includes(request.method)
      && request.headers.get('accept')?.includes('text/html')
      && !/^\/(api|admin|static|media|assets)(\/|$)/.test(url.pathname);
    if (isNavigation) return Response.redirect(destination, 308);
    return env.LIVE.fetch(new Request(destination, request));
  },
};

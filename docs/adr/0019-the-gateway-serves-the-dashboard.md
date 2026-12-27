# The gateway serves the dashboard on its own origin

The dashboard is a static build that the gateway's image contains and the gateway serves at `/`, next to its API. The page and the API therefore share one origin, so the session cookie can stay `SameSite=Strict`, no CORS rule is needed, and the streams accept a browser only if its `Origin` names the `Host` it asked. The same rule holds for every request that changes something with a session cookie, because a page on another port of the same host still gets the cookie. The gateway also stays the only public entry point.

We considered a web server in front that serves the page and forwards the API. It would give the same origin, but adds a container and a proxy that must pass on `Host`, WebSockets and slow answers correctly, for one User's traffic.

In development Vite serves the page and forwards `/v1` to a gateway, leaving `Host` as the browser sent it, so the same checks run there and nothing is switched off for it.

The dashboard keeps its place in the URL's fragment. The gateway can then answer 404 to every path it does not know, instead of the page.

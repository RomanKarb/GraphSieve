# RoSH Memory frontend routes

The React application uses `BrowserRouter` and supports direct links, browser history and refresh on each route. All pages require an authenticated session.

| Section | URL | Access |
|---|---|---|
| Overview | `/overview` | All users |
| Gallery | `/gallery` | All users |
| Duplicates | `/duplicates` | All users |
| Smart search | `/search` | All users |
| AI Memory Chat | `/memory-chat` | All users |
| Timeline | `/timeline` | All users |
| Catalogs | `/catalogs` | Administrator / owner |
| Groups | `/groups` | Administrator / owner |
| Knowledge graph | `/knowledge-graph` | All users |
| Faces | `/faces` | All users |
| Processing | `/processing` | Administrator / owner |
| AI models | `/models` | Administrator / owner |
| Settings | `/settings` | Administrator / owner |
| Accounts and sessions | `/accounts` | Controlled by backend account permissions |

`/` redirects to `/overview`. The compatibility aliases `/calendar`, `/graph` and `/chat` redirect to `/timeline`, `/knowledge-graph` and `/memory-chat` respectively. Unknown paths redirect to `/overview`.

The web server must be configured to serve `frontend/dist/index.html` for unknown non-asset paths (SPA fallback). Vite preview provides this fallback in the bundled local-server setup.

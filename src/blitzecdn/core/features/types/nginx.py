"""Nginx template fragments a capability contributes to each release."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "NginxContribution",
]


@dataclass(frozen=True, slots=True)
class NginxContribution:
    """Static Nginx template fragments shipped by a feature.

    Fragments are limited to structural insertion points, so no capability
    can replace a whole server block.

    ``origin_fragments`` sit between the origin and the edge's cache: core
    routes a site's requests through a loopback hop whose location carries
    them, so a fragment there can rewrite the origin's response headers before
    the cache reads them (nginx's cache directives take no variables). A site
    for which every origin fragment renders empty gets no hop. They are
    rendered with ``listener_port`` and ``visitor_scheme`` set to the origin's
    port and scheme.

    ``proxy_fragments`` render in visitor and origin-hop proxy locations with
    ``site`` set to the hostname's scope.
    ``proxy_variant_fragments`` has one owner and renders a variable name
    (or empty). That Nginx variable has value ``alternate_`` for requests
    eligible for the second named proxy location and is empty otherwise.
    Both named locations have the same upstream fragments and routing.
    The proxy fragment receives ``proxy_variant`` and owns the read timeout
    in the second location. The ordinary location uses the role's timeout.

    ``visitor_log_fragments`` add log-phase hooks to public site servers.
    ``status_fragments`` add locations inside the private status listener.

    ``module_fragments`` are not Nginx configuration but executable njs
    modules, rendered into the runtime's modules directory under their name
    without ``.j2``. They ship in the configuration release, so they must not
    carry a secret.

    ``page_fragments`` are not Nginx configuration either but documents a site
    serves itself, such as an error page. Each is rendered once per site, with
    ``site`` set, into ``blitzecdn_nginx_pages_dir/<site>/`` under its name
    without ``.j2``; a render that is empty or only whitespace writes no file,
    so a site that does not use a page carries none. They ship in the
    configuration release, readable by the edge's workers.
    """

    feature: str
    templates_path: Path
    http_fragments: tuple[str, ...] = ()
    server_fragments: tuple[str, ...] = ()
    access_fragments: tuple[str, ...] = ()
    upstream_fragments: tuple[str, ...] = ()
    origin_fragments: tuple[str, ...] = ()
    module_fragments: tuple[str, ...] = ()
    page_fragments: tuple[str, ...] = ()
    proxy_fragments: tuple[str, ...] = ()
    proxy_variant_fragments: tuple[str, ...] = ()
    visitor_log_fragments: tuple[str, ...] = ()
    status_fragments: tuple[str, ...] = ()

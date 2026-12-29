"""Evolution read/assignment endpoints."""
import gzip
import json
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel
from core import evolution, release_windows


router = APIRouter()

class _Assign(BaseModel):
    aid: str
    node_id: str | None = None


_ARTICLE_FIELDS = (
    'aid', 'url', 'title', 'publish_date', 'publish_time', 'attributed_version',
    'time_attribution', 'attribution', 'assignment_source', 'attribution_reason',
    'version_confirmed', 'node_id', 'generation_version', 'latest',
    'horizon_observation', 'age_days', 'window_status',
)


def _compact(report):
    result = {k: v for k, v in report.items() if k != 'release_history'}
    articles = []
    for item in report.get('articles', []):
        row = {k: item.get(k) for k in _ARTICLE_FIELDS}
        observations = item.get('observations') or []
        row.update(observations_count=len(observations), observations=observations[-1:])
        articles.append(row)
    result['articles'] = articles
    return result


def _accepts_gzip(request):
    for encoding in request.headers.get('accept-encoding', '').lower().split(','):
        name, _, quality = encoding.strip().partition(';')
        if name.strip() == 'gzip':
            try:
                return not quality or float(quality.strip().removeprefix('q=')) > 0
            except ValueError:
                return False
    return False


@lru_cache(maxsize=3)
def _response_bytes(fingerprint, args, options, compact, compress):
    # Immutable bytes avoid walking tens of thousands of observations again
    # in FastAPI's JSON encoder. Each request gets a fresh Response.
    report = evolution.contract(*args, **dict(options))
    body = json.dumps(_compact(report) if compact else report, ensure_ascii=False,
                      allow_nan=False, separators=(',', ':')).encode('utf-8')
    return gzip.compress(body, compresslevel=3, mtime=0) if compress else body


@router.get('/api/evolution')
@router.get('/api/evolution/feedback')
def api_evolution(horizon: int = 30, view: str = 'scheme', metric: str = 'likes',
                  since: str = '', until: str = '', aid: str = '', node_id: str = '',
                  as_of: str = '', version: str = '', attribution_basis: str = 'evidence',
                  compact: bool = False, request: Request = None):
    if metric not in ('reads', 'likes', 'comments', 'collects', 'favors'):
        raise HTTPException(400, '未知反馈指标')
    try:
        options = dict(as_of=as_of or None, version=version)
        if attribution_basis != 'evidence':
            options['attribution_basis'] = attribution_basis
        args = (horizon, metric, since, until, aid, node_id)
        if request is None:
            report = evolution.contract(*args, **options)
            return _compact(report) if compact else report
        compress = compact and _accepts_gzip(request)
        headers = {'Vary': 'Accept-Encoding'} if compact else {}
        if compress:
            headers['Content-Encoding'] = 'gzip'
        body = _response_bytes((evolution.read_fingerprint(), view), args,
                               tuple(options.items()), compact, compress)
        return Response(body, media_type='application/json', headers=headers)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get('/api/evolution/refreshes')
def api_refreshes():
    return evolution.refresh_status()


@router.get('/api/evolution/archive')
def api_archive():
    return evolution.archive_status()


@router.post('/api/evolution/rebuild')
def api_rebuild():
    try:
        return evolution.rebuild_local()
    except (OSError, ValueError) as exc:
        return {'ok': False, 'message': '本地更新未完成，原始记录保留：' + str(exc)}


@router.post('/api/evolution/releases/refresh')
def api_release_times_refresh():
    return release_windows.sync_releases()


@router.post('/api/evolution/assign')
def api_evolution_assign(spec: _Assign):
    try:
        evolution.assign_article(spec.aid, spec.node_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {'ok': True}


def register_evolution(app):
    """Compatibility hook for servers that use imperative registration."""
    app.include_router(router)



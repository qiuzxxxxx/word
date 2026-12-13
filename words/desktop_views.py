"""Desktop-only views and APIs for connecting the EXE client to the web server."""

import json
from urllib.error import HTTPError

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .desktop_cloud import (
    DEFAULT_CLOUD_SERVER, cloud_status_summary, fetch_cloud_avatar,
    login_to_cloud, logout_from_cloud, set_cloud_nickname, set_web_ai_enabled, sync_now,
)


def desktop_cloud_account_page(request):
    status = cloud_status_summary()
    return render(request, 'desktop_account.html', {
        'cloud_status': status,
        'default_server_url': DEFAULT_CLOUD_SERVER,
        'last_sync_at': parse_datetime(status['last_sync_at']) if status['last_sync_at'] else None,
    })


@never_cache
@require_http_methods(['GET'])
def api_desktop_cloud_avatar(request):
    image = fetch_cloud_avatar()
    if not image:
        return HttpResponse(status=404)
    return HttpResponse(image, content_type='image/webp')


@require_http_methods(['GET'])
def api_desktop_cloud_status(request):
    return JsonResponse({'success': True, **cloud_status_summary()})


@require_http_methods(['POST'])
def api_desktop_cloud_login(request):
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': '请求格式无效'}, status=400)
    if not isinstance(data, dict) or any(
        not isinstance(data.get(field, ''), str)
        for field in ('server_url', 'server_mode', 'username', 'password')
    ):
        return JsonResponse({'error': '请求格式无效'}, status=400)
    server_mode = data.get('server_mode', 'official')
    if server_mode not in ('official', 'developer'):
        return JsonResponse({'error': '请选择官网或开发者模式'}, status=400)
    server_url = DEFAULT_CLOUD_SERVER
    if server_mode == 'developer':
        server_url = data.get('server_url', '').strip()
        if not server_url:
            return JsonResponse({'error': '请填写并自行核验开发服务器地址'}, status=400)
    username = data.get('username', '').strip()
    password = data.get('password', '')
    if not username or not password:
        return JsonResponse({'error': '请填写用户名/邮箱和密码'}, status=400)
    ok, msg = login_to_cloud(server_url, username, password)
    if not ok:
        return JsonResponse({'success': False, 'error': msg}, status=400)
    return JsonResponse({'success': True, 'message': msg, **cloud_status_summary()})


@require_http_methods(['POST'])
def api_desktop_cloud_logout(request):
    try:
        logout_from_cloud()
    except OSError:
        return JsonResponse({'success': False, 'error': '无法清除本机登录状态，请检查数据目录后重试'}, status=500)
    return JsonResponse({'success': True, 'message': '已退出登录', **cloud_status_summary()})


@require_http_methods(['POST'])
def api_desktop_cloud_nickname(request):
    try:
        data = json.loads(request.body)
        nickname = data['nickname']
        if not isinstance(nickname, str) or len(nickname) > 32:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        return JsonResponse({'error': '请输入 32 个字符以内的昵称'}, status=400)
    status, result = set_cloud_nickname(nickname)
    if status in (404, 405):
        return JsonResponse({'error': '服务端尚未支持修改昵称'}, status=502)
    return JsonResponse(result, status=status)


@require_http_methods(['POST'])
def api_desktop_cloud_ai(request):
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or type(data.get('enabled')) is not bool:
        return JsonResponse({'error': '请求格式无效'}, status=400)

    try:
        count = set_web_ai_enabled(data['enabled'])
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            return JsonResponse({'error': '登录已失效，请重新登录'}, status=401)
        if error.code in (404, 405):
            return JsonResponse({'error': '服务器尚未支持网页 AI 模型，请更新宝塔服务端'}, status=502)
        return JsonResponse({'error': '网页模型服务暂时不可用，请稍后重试'}, status=502)
    except (OSError, ValueError, RecursionError):
        return JsonResponse({'error': '无法更新网页模型，请检查登录状态和网络'}, status=502)
    return JsonResponse({'success': True, 'enabled': data['enabled'], 'model_count': count})


@require_http_methods(['POST'])
def api_desktop_cloud_sync(request):
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': '请求格式无效'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': '请求格式无效'}, status=400)
    strategy = data.get('strategy') or 'auto'
    if strategy not in ('auto', 'pull'):
        return JsonResponse({'error': '无效的同步策略'}, status=400)
    ok, msg = sync_now(strategy)
    summary = cloud_status_summary()
    if not ok:
        return JsonResponse({'success': False, 'error': msg, **summary}, status=409 if summary.get('conflict') else 502)
    return JsonResponse({'success': True, 'message': msg, **summary})



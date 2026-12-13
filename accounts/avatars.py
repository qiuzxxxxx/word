from io import BytesIO
from uuid import uuid4

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils.cache import get_conditional_response, patch_cache_control
from django.views.decorators.http import require_http_methods, require_safe
from PIL import Image, ImageOps

from .auth import lock_current_account
from .models import AccountAvatar


AVATAR_SIZE = 160
AVATAR_MAX_BYTES = 24 * 1024
UPLOAD_MAX_MB = 8
UPLOAD_MAX_PIXELS = 16_000_000
IMAGE_FORMATS = ('JPEG', 'PNG', 'WEBP')


def compress_avatar(upload):
    if upload.size > UPLOAD_MAX_MB * 1024 * 1024:
        raise forms.ValidationError(f'请选择 {UPLOAD_MAX_MB} MB 以内的图片。')
    try:
        with Image.open(upload, formats=IMAGE_FORMATS) as image:
            if image.width * image.height > UPLOAD_MAX_PIXELS:
                raise forms.ValidationError('图片超过 1600 万像素，请选择分辨率较低的图片。')
            if image.format == 'JPEG':
                image.draft('RGB', (AVATAR_SIZE * 2, AVATAR_SIZE * 2))
            oriented = ImageOps.exif_transpose(image)
            mode = 'RGBA' if 'A' in oriented.getbands() or 'transparency' in oriented.info else 'RGB'
            thumbnail = ImageOps.fit(oriented.convert(mode), (AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS)
    except Image.DecompressionBombError as error:
        raise forms.ValidationError('图片超过 1600 万像素，请选择分辨率较低的图片。') from error
    except (OSError, SyntaxError, ValueError) as error:
        raise forms.ValidationError('无法读取图片，请选择 JPG、PNG 或 WebP 格式的图片。') from error

    # Save one frame without carrying forward EXIF, ICC or XMP metadata.
    thumbnail.info.clear()
    for quality, alpha_quality in ((82, 80), (65, 65), (48, 45), (32, 20)):
        with BytesIO() as output:
            thumbnail.save(output, format='WEBP', quality=quality, alpha_quality=alpha_quality, method=4)
            if output.tell() <= AVATAR_MAX_BYTES:
                return output.getvalue()
    raise forms.ValidationError('图片压缩后仍然太大，请选择另一张图片。')


class AvatarForm(forms.Form):
    image = forms.FileField(label='选择头像图片', widget=forms.FileInput(attrs={
        'accept': 'image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp',
    }), help_text=f'支持 JPG、PNG、WebP，最大 {UPLOAD_MAX_MB} MB。自动居中裁剪为 {AVATAR_SIZE} × {AVATAR_SIZE} 像素。')

    def clean_image(self):
        return compress_avatar(self.cleaned_data['image'])


def avatar_version(account_id):
    return AccountAvatar.objects.filter(account_id=account_id).values_list('version', flat=True).first()


@login_required
@require_http_methods(['GET', 'POST'])
def settings_page(request):
    form = AvatarForm()
    if request.method == 'POST':
        if request.POST.get('action') == 'remove':
            with transaction.atomic():
                account = lock_current_account(request)
                AccountAvatar.objects.filter(account=account).delete()
            messages.success(request, '已移除头像。')
            return redirect('account_profile')

        form = AvatarForm(request.POST, request.FILES)
        if form.is_valid():
            with transaction.atomic():
                account = lock_current_account(request)
                AccountAvatar.objects.update_or_create(account=account, defaults={
                    'version': uuid4(), 'image': form.cleaned_data['image'],
                })
            messages.success(request, '头像已更新。')
            return redirect('account_profile')

    return render(request, 'account_avatar.html', {
        'form': form, 'avatar_version': avatar_version(request.user.pk),
    })


@login_required
@require_safe
def image_file(request, pk, version):
    avatars = AccountAvatar.objects.filter(
        account_id=pk, version=version, account__deleted_at__isnull=True, account__user__is_active=True,
    )
    if pk != request.user.pk:
        if not request.site_state or not request.site_state.leaderboard_enabled:
            raise Http404
        avatars = avatars.filter(account__leaderboard_opt_in=True)

    etag = f'"{version.hex}"'
    response = get_conditional_response(request, etag=etag)
    if response is not None:
        if not avatars.exists():
            raise Http404
    else:
        image = avatars.values_list('image', flat=True).first()
        if image is None:
            raise Http404
        response = HttpResponse(image if request.method == 'GET' else b'', content_type='image/webp')
        response['Content-Length'] = str(len(image))

    if response.status_code in (200, 304):
        # Let the browser reuse its bytes only after access is revalidated.
        response['ETag'] = etag
        patch_cache_control(response, private=True, no_cache=True)
        request.avatar_response = True
    return response

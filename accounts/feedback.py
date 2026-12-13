from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .auth import lock_current_account
from .models import SupportMessage


def current_feedback():
    return SupportMessage.objects.filter(account__deleted_at__isnull=True)


def public_feedback():
    return (current_feedback().filter(is_public=True)
            .exclude(category=SupportMessage.Category.EMAIL_ACCESS).select_related('account__user'))


class SupportMessageForm(forms.ModelForm):
    def clean(self):
        data = super().clean()
        if data.get('category') == SupportMessage.Category.EMAIL_ACCESS:
            data['is_public'] = False
        return data

    category = forms.ChoiceField(label='留言类型', choices=SupportMessage.Category.choices, widget=forms.RadioSelect)
    is_public = forms.BooleanField(
        label='公开到全站留言板',
        required=False,
        initial=True,
        help_text='勾选后其他学习者也可在留言板查阅此问题与管理员官方解答（会严格隐藏您的联系方式）'
    )

    class Meta:
        model = SupportMessage
        fields = ['category', 'body', 'contact', 'is_public']
        labels = {'body': '问题或建议', 'contact': '联系方式', 'is_public': '公开到全站留言板'}
        widgets = {'body': forms.Textarea(attrs={'rows': 5})}
        help_texts = {
            'body': '请描述你遇到的问题或想要的改进。请勿填写密码或验证码。',
            'contact': '请填写能收到回复的邮箱、QQ 或其他联系方式。',
            'is_public': '勾选后其他学习者也可在留言板查阅此问题与管理员官方解答（会严格隐藏您的联系方式）',
        }


@login_required
@require_http_methods(['GET', 'POST'])
@sensitive_post_parameters('contact', 'body')
def submit(request):
    from_email = request.GET.get('category') == SupportMessage.Category.EMAIL_ACCESS
    initial_category = SupportMessage.Category.EMAIL_ACCESS if from_email else SupportMessage.Category.QUESTION
    form = SupportMessageForm(
        request.POST if request.method == 'POST' else None, initial={'category': initial_category, 'is_public': False}, label_suffix='',
    )
    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            account = lock_current_account(request)
            cutoff = timezone.now() - timedelta(minutes=1)
            duplicate = SupportMessage.objects.filter(account=account, created_at__gte=cutoff, **form.cleaned_data)
            if not duplicate.exists():
                form.instance.account = account
                form.save()
        messages.success(request, '留言已提交，管理员回复后将在顶部「消息」中心提醒你。')
        return redirect('account_profile')
    return render(request, 'account_feedback.html', {'form': form, 'from_email': from_email})

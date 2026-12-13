from django import template


register = template.Library()


@register.filter
def announcement_html(body):
    from accounts.announcement_content import render_announcement

    return render_announcement(body)


@register.simple_tag
def pronunciation_preferences():
    from words.models import UserSettings

    fields = ('pronunciation_on', 'auto_read', 'voice_type', 'speech_rate')
    settings = UserSettings.objects.only(*fields).first() or UserSettings()
    preferences = {field: getattr(settings, field) for field in fields}
    if not 0.5 <= preferences['speech_rate'] <= 2.0:
        preferences['speech_rate'] = 1.0
    return preferences

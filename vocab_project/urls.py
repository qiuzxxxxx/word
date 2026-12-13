from django.conf import settings
from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('', include('words.urls')),
]

if getattr(settings, 'SERVER_MODE', False):
    from accounts import avatars, control, desktop_api, feedback, leaderboard, profile
    from accounts.auth import PRESENCE_PATH, PortalLogin, PortalLogout, next_login_popup, refresh_presence
    from accounts.registration import password_reset, register

    from .server_auth import health

    handler403 = 'vocab_project.server_auth.forbidden'
    handler404 = 'vocab_project.server_auth.not_found'
    handler500 = 'vocab_project.server_auth.server_error'
    urlpatterns = [
        path('login/', PortalLogin.as_view(), name='owner_login'),
        path('logout/', PortalLogout.as_view(), name='owner_logout'),
        path('register/', register, name='register'),
        path('password-reset/', password_reset, name='password_reset'),
        path('my/', profile.profile, name='account_profile'),
        path('my/avatar/', avatars.settings_page, name='account_avatar'),
        path('avatars/<int:pk>/<uuid:version>.webp', avatars.image_file, name='account_avatar_image'),
        path('leaderboard/', leaderboard.leaderboard, name='leaderboard'),
        path('my/email/', profile.email_settings, name='account_email'),
        path('my/password/', profile.password_settings, name='account_password'),
        path('my/desktop-sessions/revoke/', profile.revoke_desktop_access, name='account_revoke_desktop'),
        path('my/feedback/', feedback.submit, name='account_feedback'),
        path('api/login-popups/next/', next_login_popup, name='next_login_popup'),
        path(PRESENCE_PATH.lstrip('/'), refresh_presence, name='refresh_presence'),
        path('healthz/', health, name='health'),
        path('control/', control.home, name='site_control'),
        path('control/online/', control.online, name='control_online'),
        path('control/registration/', control.registration_settings, name='control_registration'),
        path('control/users/batch-create/', control.batch_create_users, name='control_batch_create'),
        path('control/users/batch-delete/', control.batch_delete_users, name='control_batch_delete'),
        path('control/api-status/', control.activity, {'kind': 'api'}, name='control_api_status'),
        path('control/login-logs/', control.activity, {'kind': 'login'}, name='control_login_logs'),
        path('control/users/<int:pk>/details/', control.user_details, name='control_user_details'),
        path('control/users/<int:pk>/token/', control.user_token, name='control_user_token'),
        path('control/users/<int:pk>/token/test/', control.test_user_token, name='control_user_token_test'),
        path('control/feedback/', control.feedback_inbox, name='control_feedback'),
        path('control/feedback/<int:pk>/status/', control.feedback_status, name='control_feedback_status'),
        path('control/announcements/preview/', control.preview_announcement, name='announcement_preview'),
        path('control/<str:section>/', control.edit, name='control_new'),
        path('control/<str:section>/<int:pk>/', control.edit, name='control_edit'),
        path('control/model/<int:pk>/test/', control.test_shared_model, name='control_model_test'),
        path('control/incentive-model/<int:pk>/test/', control.test_incentive_model, name='control_incentive_model_test'),
        path('control/<str:section>/<int:pk>/action/', control.action, name='control_action'),
        path('api/desktop/login/', desktop_api.desktop_login, name='desktop_api_login'),
        path('api/desktop/logout/', desktop_api.desktop_logout, name='desktop_api_logout'),
        path('api/desktop/me/', desktop_api.desktop_me, name='desktop_api_me'),
        path('api/desktop/nickname/', desktop_api.desktop_nickname, name='desktop_api_nickname'),
        path('api/desktop/privacy/agree/', desktop_api.desktop_privacy_agree, name='desktop_api_privacy_agree'),
        path('api/desktop/login-popups/next/', desktop_api.desktop_next_login_popup, name='desktop_api_next_popup'),
        path('api/desktop/sync/pull/', desktop_api.desktop_sync_pull, name='desktop_api_sync_pull'),
        path('api/desktop/sync/push/', desktop_api.desktop_sync_push, name='desktop_api_sync_push'),
        path('api/desktop/learn-resume/', desktop_api.desktop_learn_resume, name='desktop_api_learn_resume'),
        path('api/desktop/review-resume/', desktop_api.desktop_learn_resume, {'session': 'review'}, name='desktop_api_review_resume'),
        path('api/desktop/ai/access/', desktop_api.desktop_ai_access, name='desktop_api_ai_access'),
        path('api/desktop/ai/proxy/', desktop_api.desktop_ai_proxy, name='desktop_api_ai_proxy'),
        path('api/desktop/token-grant/', desktop_api.desktop_token_grant, name='desktop_api_token_grant'),
        path('api/desktop/messages/', desktop_api.desktop_messages, name='desktop_api_messages'),
        path('api/desktop/messages/read/', desktop_api.desktop_messages_read, name='desktop_api_messages_read'),
        path('api/desktop/messages/post/', desktop_api.desktop_messages_post, name='desktop_api_messages_post'),
        path('api/desktop/leaderboard/', desktop_api.desktop_leaderboard, name='desktop_api_leaderboard'),
        path('api/desktop/avatars/<int:pk>/<uuid:version>.webp', desktop_api.desktop_avatar, name='desktop_api_avatar'),
        path('', include('words.urls')),
    ]

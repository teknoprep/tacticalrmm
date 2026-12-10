from django.urls import path

from . import views

urlpatterns = [
    path("summary/", views.GetBackupSummary.as_view()),
    path("runs/", views.GetRunBackupRuns.as_view()),
    path("runs/<int:pk>/log/", views.GetRunLog.as_view()),
    path("runs/<int:pk>/cancel/", views.CancelRun.as_view()),
    # "policies" in the API, "Jobs" in the UI
    path("policies/", views.GetAddJobs.as_view()),
    path("policies/<int:pk>/", views.GetUpdateDeleteJob.as_view()),
    path("policies/<int:pk>/hosts/<str:agent_id>/override/", views.HostJobOverride.as_view()),
    # "storage" in the API, "Locations" in the UI
    path("storage/", views.GetAddStorage.as_view()),
    path("storage/<int:pk>/", views.GetUpdateDeleteStorage.as_view()),
    path("storage/<int:pk>/browse/", views.BrowseStorage.as_view()),
    path("storage/<int:pk>/hosts/", views.GetBrowseHosts.as_view()),
    path("browse/<int:pk>/", views.GetBrowse.as_view()),
    path("restores/", views.GetAddRestores.as_view()),
    path("restores/<int:pk>/", views.GetRestore.as_view()),
    path("restores/<int:pk>/log/", views.GetRestoreLog.as_view()),
    path("restores/<int:pk>/cancel/", views.CancelRestore.as_view()),
    path("hosts/", views.GetBackupHosts.as_view()),
    path("report/", views.GetBackupReport.as_view()),
    path("notify/", views.GetAddNotify.as_view()),
    path("notify/<int:pk>/", views.GetUpdateDeleteNotify.as_view()),
    path("notify/<int:pk>/send/", views.SendNotify.as_view()),
    path("hosts/<str:agent_id>/", views.UpdateBackupHost.as_view()),
    # restore validation on temporary Proxmox VMs
    path("validation/hosts/", views.GetAddValidationHosts.as_view()),
    path("validation/hosts/<int:pk>/", views.GetUpdateDeleteValidationHost.as_view()),
    path("validation/hosts/<int:pk>/test/", views.TestValidationHost.as_view()),
    path("validation/hosts/<int:pk>/provision/", views.ProvisionValidationHost.as_view()),
    path("validation/isolation-rules/", views.GetAddIsolationRules.as_view()),
    path("validation/isolation-rules/<int:pk>/", views.GetUpdateDeleteIsolationRule.as_view()),
    path("validation/templates/", views.GetAddValidationTemplates.as_view()),
    path("validation/templates/<int:pk>/", views.GetUpdateDeleteValidationTemplate.as_view()),
    path("validation/schedules/", views.GetAddValidationSchedules.as_view()),
    path("validation/schedules/<int:pk>/", views.GetUpdateDeleteValidationSchedule.as_view()),
    path("validation/schedules/<int:pk>/run/", views.RunValidationNow.as_view()),
    path("validation/runs/", views.GetValidationRuns.as_view()),
    path("validation/runs/<int:pk>/", views.GetValidationRun.as_view()),
    path("validation/runs/<int:pk>/log/", views.GetValidationRunLog.as_view()),
    path("validation/runs/<int:pk>/cancel/", views.CancelValidationRun.as_view()),
    # called by the runner on the agent, authenticated by the run's one-time token
    path("agent/job/", views.AgentJob.as_view()),
    path("agent/report/", views.AgentReport.as_view()),
    path("agent/log/", views.AgentLog.as_view()),
    path("agent/cancel/", views.AgentCancel.as_view()),
    path("agent/validate/job/", views.AgentValidateJob.as_view()),
    path("agent/validate/report/", views.AgentValidateReport.as_view()),
    path("agent/validate/cancel/", views.AgentValidateCancel.as_view()),
]

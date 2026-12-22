from django.urls import include, path
from rest_framework.routers import DefaultRouter
from .id_cards import (
    IdCardRequestViewSet,
    IdOfficeClassesView,
    IdOfficeSchoolsView,
    IdOfficeStudentPhotoView,
    IdOfficeTeacherSetupLinkView,
    IdOfficeTeachersView,
)
from .id_card_templates import IdCardTemplateViewSet
from .views import CityViewSet, SchoolBranchViewSet, SchoolClassViewSet, SchoolViewSet, StudentImportViewSet, StudentViewSet

router = DefaultRouter()
router.register("cities", CityViewSet, basename="city")
router.register("schools", SchoolViewSet, basename="school")
router.register("branches", SchoolBranchViewSet, basename="branch")
router.register("classes", SchoolClassViewSet, basename="school-class")
router.register("students", StudentViewSet, basename="student")
router.register("student-imports", StudentImportViewSet, basename="student-import")
router.register("id-card-requests", IdCardRequestViewSet, basename="id-card-request")
router.register("id-card-templates", IdCardTemplateViewSet, basename="id-card-template")

urlpatterns = [
    # Convenience alias: upload straight to /api/students/import/
    path(
        "students/import/",
        StudentImportViewSet.as_view({"post": "create"}),
        name="student-import-upload",
    ),
    path("id-office/schools/", IdOfficeSchoolsView.as_view()),
    path("id-office/schools/<uuid:pk>/", IdOfficeSchoolsView.as_view()),
    path("id-office/classes/", IdOfficeClassesView.as_view()),
    path("id-office/classes/<uuid:pk>/", IdOfficeClassesView.as_view()),
    path("id-office/teachers/", IdOfficeTeachersView.as_view()),
    path("id-office/teachers/<uuid:pk>/", IdOfficeTeachersView.as_view()),
    path("id-office/teachers/<uuid:pk>/setup-link/", IdOfficeTeacherSetupLinkView.as_view()),
    path("id-office/students/<uuid:pk>/photo/", IdOfficeStudentPhotoView.as_view()),
    path("", include(router.urls)),
]

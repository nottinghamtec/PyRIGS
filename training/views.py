import reversion

from django.shortcuts import get_object_or_404, render
from django.urls import reverse_lazy
from django.views import generic
from django.utils import timezone
from django.utils.html import escape
from django.db import transaction
from django.db.models import Q, Count, Prefetch
from django.db.utils import IntegrityError

from PyRIGS.views import is_ajax, ModalURLMixin, get_related, PrintListView
from training import models, forms
from users import views


class ItemList(generic.ListView):
    template_name = "item_list.html"
    model = models.TrainingItem

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Training Items"
        items = models.TrainingItem.objects.select_related("category")
        context["categories"] = models.TrainingCategory.objects.prefetch_related(
            Prefetch("items", queryset=items.prefetch_related(Prefetch("prerequisites", queryset=items)))
        )
        return context


class ItemListExport(PrintListView):
    model = models.TrainingItem
    template_name = "item_list.xml"

    def get_queryset(self):
        return self.model.objects.filter(active=True)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["filename"] = "TrainingItemList.pdf"
        context["categories"] = models.TrainingCategory.objects.all()
        return context


def get_trainee(pk):
    return get_object_or_404(models.Trainee._base_manager, pk=pk)


def is_deactivated(trainee):
    return not (trainee.is_active and trainee.is_approved)


def can_view_deactivated(user):
    return user.is_supervisor or user.is_superuser


def deactivated_response(request, trainee):
    return render(
        request,
        "trainee_deactivated.html",
        {"object": trainee, "page_title": f"{escape(trainee.get_full_name())}'s Training Record"},
    )


class TraineeDetail(views.ProfileDetail):
    template_name = "trainee_detail.html"
    model = models.Trainee

    def get_queryset(self):
        return self.model._base_manager.prefetch_related("qualifications_obtained")

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if is_deactivated(self.object) and not can_view_deactivated(request.user):
            return deactivated_response(request, self.object)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["deactivated"] = is_deactivated(self.object)
        if self.request.user.pk == self.object.pk:
            context["page_title"] = "Your Training Record"
        else:
            context["page_title"] = f"{escape(self.object.get_full_name())}'s Training Record"
        context["started_levels"] = self.object.started_levels()
        context["completed_levels"] = self.object.level_qualifications.all()
        context["categories"] = models.TrainingCategory.objects.all().prefetch_related("items")
        return context


class TraineeItemDetailLegacy(generic.ListView):
    model = models.TrainingItemQualification
    template_name = "trainee_item_list.html"

    def get(self, request, *args, **kwargs):
        self.trainee = get_trainee(self.kwargs["pk"])
        if is_deactivated(self.trainee) and not can_view_deactivated(request.user):
            return deactivated_response(request, self.trainee)
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        return (
            self.trainee.qualifications_obtained.search(self.request.GET.get("q"))
            .order_by("item__category__reference_number", "item__reference_number")
            .select_related("item", "trainee")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        trainee = self.trainee
        context["trainee"] = trainee
        context["deactivated"] = is_deactivated(trainee)
        context["page_title"] = f"Detailed Training Record for <a href='{trainee.get_absolute_url()}'>{trainee}</a>"
        return context


class TraineeItemDetail(TraineeItemDetailLegacy):
    template_name = "trainee_item_record.html"

    def get_queryset(self):
        return self.trainee.qualifications_obtained.select_related("supervisor").order_by("-date", "-pk")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        query = (self.request.GET.get("q") or "").strip()
        by_item = {}
        for qual in self.object_list:
            by_item.setdefault(qual.item_id, []).append(qual)

        items = models.TrainingItem.objects.select_related("category").filter(Q(active=True) | Q(pk__in=by_item))
        if query:
            matching = self.trainee.qualifications_obtained.search(query).values("item")
            items = items.filter(
                Q(pk__in=matching) | Q(name__icontains=query) | Q(category__name__icontains=query) | Q(display_id=query)
            ).distinct()

        categories = []
        tracked = 0
        for item in items.order_by("category__reference_number", "reference_number"):
            item.records = by_item.get(item.pk, [])
            best = max(item.records, key=lambda q: q.depth) if item.records else None
            item.best = best.depth if best else None
            item.best_display = best.get_depth_display() if best else None
            tracked += bool(item.records)
            if not categories or categories[-1]["category"].pk != item.category_id:
                categories.append({"category": item.category, "items": []})
            categories[-1]["items"].append(item)
        for entry in categories:
            entry["tracked"] = sum(1 for i in entry["items"] if i.records)

        context["categories"] = categories
        context["total_items"] = sum(len(c["items"]) for c in categories)
        context["tracked_items"] = tracked
        context["query"] = query
        return context


class LevelDetail(generic.DetailView):
    template_name = "level_detail.html"
    model = models.TrainingLevel

    def get(self, request, *args, **kwargs):
        if "u" in kwargs:
            trainee = get_trainee(kwargs["u"])
            if is_deactivated(trainee) and not can_view_deactivated(request.user):
                return deactivated_response(request, trainee)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"Training Level {self.object} {self.object.get_icon}"
        context["users_with"] = map(
            lambda qual: qual.trainee, models.TrainingLevelQualification.objects.filter(level=self.object)
        )
        context["u"] = get_trainee(self.kwargs["u"]) if "u" in self.kwargs else self.request.user
        return context


class LevelList(generic.ListView):
    model = models.TrainingLevel
    template_name = "level_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "All Training Levels"
        return context


class TraineeList(generic.ListView):
    model = models.Trainee
    template_name = "trainee_list.html"
    paginate_by = 25

    def get_queryset(self):
        objects = self.model.objects.search(self.request.GET.get("q"))

        if self.request.GET.get("is_supervisor", ""):
            objects = objects.filter(is_supervisor=True)

        return (
            objects.annotate(
                num_qualifications=Count(
                    "qualifications_obtained",
                    filter=Q(qualifications_obtained__depth=models.TrainingItemQualification.PASSED_OUT),
                )
            )
            .order_by("-num_qualifications")
            .prefetch_related("level_qualifications", "qualifications_obtained", "qualifications_obtained__item")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = "Training Profile List"
        return context


class AddQualification(generic.CreateView, ModalURLMixin):
    template_name = "edit_training_record.html"
    model = models.TrainingItemQualification
    form_class = forms.AddQualificationForm

    def form_valid(self, form, *args, **kwargs):
        reversion.add_to_revision(form.cleaned_data["trainee"])
        return super().form_valid(form, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["depths"] = models.TrainingItemQualification.CHOICES
        if is_ajax(self.request):
            context["override"] = "base_ajax.html"
        else:
            context["override"] = "base_training.html"
        trainee = models.Trainee.objects.get(pk=self.kwargs["pk"])
        context["page_title"] = f"Add Qualification for {trainee}"
        get_related(context["form"], context)
        return context

    def get_success_url(self):
        return self.get_close_url("add_qualification", "trainee_detail")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["pk"] = self.kwargs["pk"]
        kwargs["user"] = self.request.user
        return kwargs


class EditQualification(generic.UpdateView, ModalURLMixin):
    template_name = "edit_training_record.html"
    model = models.TrainingItemQualification
    form_class = forms.QualificationForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_queryset(self):
        queryset = super().get_queryset()
        if not self.request.user.is_supervisor:  # Technicians may only edit records they delivered
            queryset = queryset.filter(supervisor=self.request.user.pk)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["depths"] = models.TrainingItemQualification.CHOICES
        context["page_title"] = f"Edit Qualification <em>{self.object}</em> for {escape(self.object.trainee)}"
        get_related(context["form"], context)
        return context

    @transaction.atomic()
    @reversion.create_revision()
    def form_valid(self, form, *args, **kwargs):
        reversion.add_to_revision(form.cleaned_data["trainee"])
        return super().form_valid(form, *args, **kwargs)

    def get_success_url(self):
        return self.get_close_url("edit_qualification", "trainee_item_detail")


class AddLevelRequirement(generic.CreateView, ModalURLMixin):
    template_name = "add_level_requirement.html"
    model = models.TrainingLevelRequirement
    form_class = forms.RequirementForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        level = models.TrainingLevel.objects.get(pk=self.kwargs["pk"])
        context["page_title"] = f"Add Requirements to Training Level {level}"
        get_related(context["form"], context)
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["pk"] = self.kwargs["pk"]
        return kwargs

    def get_success_url(self):
        return self.get_close_url("level_detail", "level_detail")

    @transaction.atomic()
    @reversion.create_revision()
    def form_valid(self, form, *args, **kwargs):
        reversion.add_to_revision(form.cleaned_data["level"])
        return super().form_valid(form, *args, **kwargs)


class RemoveRequirement(generic.DeleteView):
    model = models.TrainingLevelRequirement
    template_name = "traininglevelrequirement_confirm_delete.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"Delete Requirement '{self.object}' from Training Level {self.object.level}?"
        return context

    def get_success_url(self):
        return self.request.POST.get("next")

    @transaction.atomic()
    @reversion.create_revision()
    def delete(self, *args, **kwargs):
        reversion.add_to_revision(self.get_object().level)
        return super().delete(*args, **kwargs)


class ConfirmLevel(generic.RedirectView):
    @transaction.atomic()
    @reversion.create_revision()
    def get_redirect_url(self, *args, **kwargs):
        trainee = models.Trainee.objects.get(pk=kwargs["pk"])
        level_qualification, created = models.TrainingLevelQualification.objects.get_or_create(
            trainee=trainee, level=models.TrainingLevel.objects.get(pk=kwargs["level_pk"])
        )

        if created:
            user = self.request.user
            reversion.set_user(user)
            level_qualification.confirmed_by = self.request.user
            level_qualification.confirmed_on = timezone.now()
            level_qualification.save()
            reversion.add_to_revision(trainee)

        return reverse_lazy("trainee_detail", kwargs={"pk": kwargs["pk"]})


class SessionLog(generic.FormView):
    template_name = "session_log_form.html"
    form_class = forms.SessionLogForm
    success_url = reverse_lazy("trainee_list")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form, *args, **kwargs):
        for trainee in form.cleaned_data.get("trainees", []):
            for depth in models.TrainingItemQualification.CHOICES:
                for item in form.cleaned_data.get(f"items_{depth[0]}", []):
                    try:
                        with transaction.atomic():
                            models.TrainingItemQualification.objects.create(
                                trainee=trainee,
                                item=item,
                                supervisor=form.cleaned_data.get("supervisor"),
                                depth=depth[0],
                                notes=form.cleaned_data.get("notes"),
                                date=form.cleaned_data.get("date"),
                            )
                            reversion.add_to_revision(trainee)
                    except IntegrityError:
                        pass  # There was an attempt to create a duplicate qualification, ignore it
        return super().form_valid(form, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["depths"] = models.TrainingItemQualification.CHOICES
        context["page_title"] = "Log Training Session"
        if not self.request.user.is_supervisor:
            context["deliverable_items"] = self.get_deliverable_items()
        get_related(context["form"], context)
        return context

    def get_deliverable_items(self):
        """Active items the current user may deliver training in, grouped by category, using the same test as form validation"""
        trainee = models.Trainee.objects.get(pk=self.request.user.pk)
        items = (
            models.TrainingItem.objects.filter(active=True)
            .filter(Q(technician_can_train=True) | Q(category__training_level__level=models.TrainingLevel.SUPERVISOR))
            .select_related("category", "category__training_level")
        )
        grouped = {}
        for item in items:
            item.can_pass_out = trainee.can_deliver_training(item, models.TrainingItemQualification.PASSED_OUT)
            if item.can_pass_out or trainee.can_deliver_training(item, models.TrainingItemQualification.COMPLETE):
                grouped.setdefault(item.category, []).append(item)
        return list(grouped.items())


class ItemQualifications(generic.ListView):
    template_name = "item_qualification_list.html"
    model = models.TrainingItemQualification
    paginate_by = 40

    def get_queryset(self):
        return (
            models.TrainingItemQualification.objects.filter(item=self.kwargs["pk"])
            .order_by("-depth")
            .select_related("trainee")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["page_title"] = f"People Qualified In {models.TrainingItem.objects.get(pk=self.kwargs['pk'])}"
        return context

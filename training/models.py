from RIGS.models import Profile, filter_by_pk
from reversion import revisions as reversion
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils.safestring import mark_safe
from versioning.versioning import RevisionMixin
from PyRIGS.search_fields import search_indexes, search_vector_field
from queryable_properties.properties import queryable_property
from queryable_properties.managers import QueryablePropertiesManager


class TraineeManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True, is_approved=True)

    def search(self, query=None):
        qs = self.get_queryset()
        if query is not None:
            or_lookup = Q(first_name__icontains=query) | Q(last_name__icontains=query) | Q(initials__icontains=query)
            or_lookup = filter_by_pk(or_lookup, query)
            qs = qs.filter(or_lookup).distinct()  # distinct() is often necessary with Q lookups
        return qs


@reversion.register(for_concrete_model=False, fields=["is_supervisor"])
class Trainee(Profile, RevisionMixin):
    class Meta:
        proxy = True

    objects = TraineeManager()

    # FIXME use queryset
    def started_levels(self):
        return [
            level
            for level in TrainingLevel.objects.all()
            if level.percentage_complete(self) > 0
            and level.pk not in self.level_qualifications.values_list("level", flat=True)
        ]

    @property
    def confirmed_levels(self):
        return self.level_qualifications.exclude(confirmed_on=None).select_related("level")

    @property
    def is_technician(self):
        return (
            self.confirmed_levels.filter(level__level=TrainingLevel.TECHNICIAN)
            .exclude(level__department=TrainingLevel.HAULAGE)
            .exclude(level__department__isnull=True)
            .exists()
        )

    @property
    def is_driver(self):
        return self.confirmed_levels.filter(level__department=TrainingLevel.HAULAGE).exists()

    @property
    def can_log_training(self):
        """Whether this person may use the training logging pages at all"""
        category_levels = TrainingCategory.objects.exclude(training_level=None).values("training_level")
        return (
            self.is_supervisor or self.is_technician or self.confirmed_levels.filter(level__in=category_levels).exists()
        )

    def can_deliver_training(self, item, depth):
        """Whether this person may record training of the given depth in the item (i.e. be named as the supervisor)

        - Supervisors may deliver anything.
        - Passing out requires holding a Supervisor level set on the item's category (e.g. Haulage Supervisor)
          and being passed out in the item oneself.
        - Anyone who may pass people out in an item may also record Started/Complete in it.
        - Otherwise, Started/Complete require the item to be technician trainable and the person to be passed out in
          it themselves, and to hold the category's level, or to be a technician if the category has none."""
        if self.is_supervisor:
            return True
        training_level = item.category.training_level
        can_pass_out = (
            training_level is not None
            and training_level.level == TrainingLevel.SUPERVISOR
            and self.confirmed_levels.filter(level=training_level).exists()
            and self.is_user_qualified_in(item, TrainingItemQualification.PASSED_OUT)
        )
        if depth == TrainingItemQualification.PASSED_OUT or can_pass_out:
            return can_pass_out
        if not item.technician_can_train:
            return False
        if training_level is None:
            is_permitted = self.is_technician
        else:
            is_permitted = self.confirmed_levels.filter(level=training_level).exists()
        return is_permitted and self.is_user_qualified_in(item, TrainingItemQualification.PASSED_OUT)

    def get_records_of_depth(self, depth):
        return self.qualifications_obtained.filter(depth=depth).select_related("item", "trainee", "supervisor")

    def is_user_qualified_in(self, item, required_depth):
        return (
            self.qualifications_obtained.values("item", "depth")
            .filter(item=item)
            .filter(depth__gte=required_depth)
            .exists()
        )

    def get_absolute_url(self):
        return reverse("trainee_detail", kwargs={"pk": self.pk})

    @property
    def display_id(self):
        return str(self)


class TrainingCategory(models.Model):
    reference_number = models.IntegerField(unique=True)
    name = models.CharField(max_length=50)
    training_level = models.ForeignKey(
        "TrainingLevel",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text="If this is set, technicians must hold this level (e.g. Sound Technician) to deliver training in technician-trainable items in this category, and holders of a Supervisor level (e.g. Haulage Supervisor) may pass people out in it. If not set, any technician may deliver training in technician-trainable items.",
    )

    def __str__(self):
        return f"{self.reference_number}. {self.name}"

    class Meta:
        verbose_name_plural = "Training Categories"
        ordering = ["reference_number"]


class TrainingItemManager(QueryablePropertiesManager):
    def search(self, query=None):
        qs = self.get_queryset()
        if query is not None:
            or_lookup = Q(name__icontains=query) | Q(description__icontains=query) | Q(display_id=query)
            qs = qs.filter(or_lookup).distinct()  # distinct() is often necessary with Q lookups
        return qs


@reversion.register
class TrainingItem(models.Model):
    reference_number = models.IntegerField()
    category = models.ForeignKey("TrainingCategory", related_name="items", on_delete=models.CASCADE)
    name = models.CharField(max_length=50)
    description = models.TextField(blank=True)
    active = models.BooleanField(default=True)
    technician_can_train = models.BooleanField(
        default=False,
        help_text="Technicians in this item's department who are passed out on it may deliver training up to Training Complete",
    )
    prerequisites = models.ManyToManyField("self", symmetrical=False, blank=True)
    search_vector = search_vector_field(name="A", description="B")

    objects = TrainingItemManager()

    @queryable_property
    def display_id(self):
        return f"{self.category.reference_number}.{self.reference_number}"

    @property
    def display_name(self):
        return f"{self.display_id} | {self.name}"

    @display_id.filter
    @classmethod
    def display_id(cls, lookup, value):
        if "." in str(value):
            try:
                category_number, number = value.split(".", 2)
                if category_number and number:
                    return Q(category__reference_number=int(category_number), reference_number=int(number))
            except ValueError:
                pass
        return models.Q()

    def __str__(self):
        name = f"{self.display_id} {self.name}"
        if not self.active:
            name += " (inactive)"
        return name

    def get_absolute_url(self):
        return reverse("item_list")

    def has_prereqs(self):
        return self.prerequisites.all().exists()

    def user_has_requirements(self, user):
        # Always true if there are no prerequisites, otherwise get a set of prerequsite IDs and check if they are a subset of the set of qualification IDs
        return not self.has_prereqs() or set(self.prerequisites.values_list("pk", flat=True)).issubset(
            set(user.qualifications_obtained.values_list("item", flat=True))
        )

    @staticmethod
    def user_has_qualification(item, user, depth):
        return user.qualifications_obtained.only("item", "depth").filter(item=item, depth__gte=depth).exists()

    class Meta:
        indexes = search_indexes("trainingitem", trigram_fields=["name"])
        constraints = [
            models.UniqueConstraint(
                fields=["reference_number", "active", "category"], name="unique_reference_number_active_category"
            )
        ]
        ordering = ["category__reference_number", "reference_number"]


class TrainingItemQualificationManager(QueryablePropertiesManager):
    def search(self, query=None):
        qs = self.get_queryset().select_related("item", "supervisor", "item__category")
        if query is not None:
            or_lookup = (
                Q(item__name__icontains=query)
                | Q(supervisor__first_name__icontains=query)
                | Q(supervisor__last_name__icontains=query)
                | Q(item__category__name__icontains=query)
                | Q(item__display_id=query)
            )

            try:
                or_lookup = Q(item__category__reference_number=int(query)) | or_lookup
            except:  # noqa
                pass

            qs = qs.filter(or_lookup).distinct()
        return qs


@reversion.register
class TrainingItemQualification(models.Model, RevisionMixin):
    STARTED = 0
    COMPLETE = 1
    PASSED_OUT = 2
    CHOICES = (
        (STARTED, "Training Started"),
        (COMPLETE, "Training Complete"),
        (PASSED_OUT, "Passed Out"),
    )
    item = models.ForeignKey("TrainingItem", on_delete=models.CASCADE)
    depth = models.IntegerField(choices=CHOICES)
    trainee = models.ForeignKey("Trainee", related_name="qualifications_obtained", on_delete=models.CASCADE)
    date = models.DateField()
    # TODO Remember that some training is external. Support for making an organisation the trainer?
    supervisor = models.ForeignKey("Trainee", related_name="qualifications_granted", on_delete=models.CASCADE)
    notes = models.TextField(blank=True)
    # TODO Maximum depth - some things stop at Complete and you can't be passed out in them

    objects = TrainingItemQualificationManager()

    session_template = "partials/qualification_session.html"
    session_detail_template = "partials/qualification_session_detail.html"

    @classmethod
    def summarise_sessions(cls, sessions):
        qualifications = [qualification for session in sessions for qualification in session]
        people = Profile._base_manager.in_bulk(
            {q.trainee_id for q in qualifications} | {q.supervisor_id for q in qualifications}
        )
        items = TrainingItem._base_manager.select_related("category").in_bulk({q.item_id for q in qualifications})
        return [cls.summarise_session(session, people, items) for session in sessions]

    @classmethod
    def summarise_session(cls, qualifications, people, items):
        rows = {}
        for qualification in qualifications:
            key = (qualification.item_id, qualification.depth)
            row = rows.setdefault(
                key,
                {
                    "item": items.get(qualification.item_id),
                    "depth": qualification.get_depth_display(),
                    "colour": cls.get_colour_from_depth(qualification.depth),
                    "trainees": [],
                },
            )
            row["trainees"].append(people.get(qualification.trainee_id))
        trainees = {qualification.trainee_id for qualification in qualifications}
        supervisors = {people[q.supervisor_id].name for q in qualifications if q.supervisor_id in people}
        dates = sorted({qualification.date for qualification in qualifications})
        notes = {qualification.notes for qualification in qualifications}
        first = next(iter(rows.values()))
        return {
            "title": "Training session" if len(qualifications) > 1 else "Training qualification",
            "total": len(qualifications),
            "trainee_count": len(trainees),
            "item_count": len({qualification.item_id for qualification in qualifications}),
            "rows": sorted(rows.values(), key=lambda row: (str(row["item"]), row["depth"])),
            "first": first,
            "supervisors": sorted(supervisors),
            "first_date": dates[0],
            "last_date": dates[-1],
            "notes": notes.pop() if len(notes) == 1 else "",
        }

    def clean(self):
        errdict = {}
        # Validate supervisor can train in this item
        if hasattr(self, "supervisor"):  # This will be false if form validation fails
            if not self.supervisor.can_deliver_training(self.item, self.depth):
                errdict["supervisor"] = "Selected supervisor must actually *be* a supervisor..."
        # Item requirements only apply to being passed out
        if self.depth == TrainingItemQualification.PASSED_OUT and not self.item.user_has_requirements(self.trainee):
            errdict["item"] = "Missing prerequisites"
        if errdict != {}:  # If there was an error when validation
            raise ValidationError(errdict)

    def __str__(self):
        return f"{self.get_depth_display()} in {self.item} on {self.date.strftime('%b %d %Y')}"

    @property
    def activity_feed_string(self):
        return f"{self.trainee} {self.get_depth_display().lower()} in {self.item}"

    @classmethod
    def get_colour_from_depth(cls, depth):
        if depth == 0:
            return "warning"
        if depth == 1:
            return "success"

        return "info"

    def get_absolute_url(self):
        return reverse("edit_qualification", kwargs={"pk": self.pk})

    class Meta:
        constraints = [models.UniqueConstraint(fields=["trainee", "item", "depth"], name="unique_trainee_item_depth")]
        order_with_respect_to = "item"


# Levels
@reversion.register(follow=["requirements"])
class TrainingLevel(models.Model, RevisionMixin):
    description = models.TextField(blank=True)
    TA = 0
    TECHNICIAN = 1
    SUPERVISOR = 2
    CHOICES = (
        (TA, "Technical Assistant"),
        (TECHNICIAN, "Technician"),
        (SUPERVISOR, "Supervisor"),
    )
    SOUND = 0
    LIGHTING = 1
    POWER = 2
    RIGGING = 3
    HAULAGE = 4
    DEPARTMENTS = (
        (SOUND, "Sound"),
        (LIGHTING, "Lighting"),
        (POWER, "Power"),
        (RIGGING, "Rigging"),
        (HAULAGE, "Haulage"),
    )
    department = models.IntegerField(
        choices=DEPARTMENTS, null=True, blank=True
    )  # N.B. Technical Assistant does not have a department
    level = models.IntegerField(choices=CHOICES)
    prerequisite_levels = models.ManyToManyField("self", related_name="prerequisites", symmetrical=False, blank=True)
    icon = models.CharField(null=True, blank=True, max_length=20)

    class Meta:
        ordering = ["department", "level"]

    @property
    def department_colour(self):
        if self.department == self.SOUND:
            return "info"
        if self.department == self.LIGHTING:
            return "dark"
        if self.department == self.POWER:
            return "danger"
        if self.department == self.RIGGING:
            return "warning"
        if self.department == self.HAULAGE:
            return "light"

        return "primary"

    def get_requirements_of_depth(self, depth):
        return self.requirements.filter(depth=depth)

    @property
    def is_common_competencies(self):
        return self.department is None and self.level > 0

    @property
    def started_requirements(self):
        return self.get_requirements_of_depth(TrainingItemQualification.STARTED)

    @property
    def complete_requirements(self):
        return self.get_requirements_of_depth(TrainingItemQualification.COMPLETE)

    @property
    def passed_out_requirements(self):
        return self.get_requirements_of_depth(TrainingItemQualification.PASSED_OUT)

    def percentage_complete(self, user):
        needed_qualifications = self.requirements.all().select_related("item")
        relavant_qualifications = 0.0
        # TODO Efficiency...
        for req in needed_qualifications:
            if user.is_user_qualified_in(req.item, req.depth):
                relavant_qualifications += 1.0

        if len(needed_qualifications) > 0:
            return int(relavant_qualifications / float(len(needed_qualifications)) * 100)

        return 0

    def user_has_requirements(self, user):
        has_required_items = all(
            TrainingItem.user_has_qualification(req.item, user, req.depth) for req in self.requirements.all()
        )
        # Always true if there are no prerequisites, otherwise get a set of prerequsite IDs and check if they are a subset of the set of qualification IDs
        has_required_levels = not self.prerequisite_levels.all().exists() or set(
            self.prerequisite_levels.values_list("pk", flat=True)
        ).issubset(set(user.level_qualifications.values_list("level", flat=True)))
        return has_required_items and has_required_levels

    def __str__(self):
        if self.department is None:
            if self.level == self.TA:
                return self.get_level_display()
            else:
                return f"{self.get_level_display()} Common Competencies"
        else:
            return f"{self.get_department_display()} {self.get_level_display()}"

    @property
    def activity_feed_string(self):
        return str(self)

    def get_absolute_url(self):
        return reverse("level_detail", kwargs={"pk": self.pk})

    @property
    def get_icon(self):
        if self.icon is not None:
            icon = f"<span class='fas fa-{self.icon}'></span>"
        else:
            icon = "".join([w[0] for w in str(self).split()])
        return mark_safe(
            f"<span class='badge text-bg-{self.department_colour} rounded-pill' data-bs-toggle='tooltip' title='{str(self)}'>{icon}</span>"
        )


@reversion.register
class TrainingLevelRequirement(models.Model, RevisionMixin):
    level = models.ForeignKey("TrainingLevel", related_name="requirements", on_delete=models.CASCADE)
    item = models.ForeignKey("TrainingItem", on_delete=models.CASCADE)
    depth = models.IntegerField(choices=TrainingItemQualification.CHOICES)

    reversion_hide = True

    def __str__(self):
        depth = TrainingItemQualification.CHOICES[self.depth][1]
        return f"{depth} in {self.item}"

    class Meta:
        constraints = [models.UniqueConstraint(fields=["level", "item"], name="unique_level_item")]


@reversion.register
class TrainingLevelQualification(models.Model, RevisionMixin):
    trainee = models.ForeignKey("Trainee", related_name="level_qualifications", on_delete=models.CASCADE)
    level = models.ForeignKey("TrainingLevel", on_delete=models.CASCADE)
    confirmed_on = models.DateTimeField(null=True)
    confirmed_by = models.ForeignKey("Trainee", related_name="confirmer", on_delete=models.CASCADE, null=True)

    @property
    def get_icon(self):
        return self.level.get_icon

    def clean(self):
        if self.level.level >= TrainingLevel.SUPERVISOR and self.level.department != TrainingLevel.HAULAGE:
            self.trainee.is_supervisor = True
            self.trainee.save()

    def __str__(self):
        if self.level.is_common_competencies:
            return f"{self.trainee} is qualified in the {self.level}"
        return f"{self.trainee} is qualified as a {self.level}"

    @property
    def activity_feed_string(self):
        return str(self)

    def get_absolute_url(self):
        return reverse("trainee_detail", kwargs={"pk": self.trainee_id})

    class Meta:
        constraints = [models.UniqueConstraint(fields=["trainee", "level"], name="unique_trainee_level")]
        ordering = ["-confirmed_on"]

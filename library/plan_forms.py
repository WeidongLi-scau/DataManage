"""Project-scoped inputs for the planning board."""

from django import forms
from django.utils import timezone

from library.forms import BoundedModelChoiceField, BoundedModelMultipleChoiceField, _format_reviewer_label
from library.models import ProjectMilestone, ProjectTask
from library.services.project_plan import CLOSED, plan_people


class MilestoneForm(forms.ModelForm):
    class Meta:
        model = ProjectMilestone
        fields = ["title", "start_date", "deadline", "description"]
        widgets = {
            "start_date": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date", "min": "1900-01-01", "max": "9998-12-31"}
            ),
            "deadline": forms.DateInput(
                format="%Y-%m-%d", attrs={"type": "date", "min": "1900-01-01", "max": "9998-12-31"}
            ),
            "description": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk:
            self.instance.group = group
            self.initial.setdefault("start_date", timezone.localdate())

    def clean(self):
        values = super().clean()
        for field in ("start_date", "deadline"):
            if field in values and not 1900 <= values[field].year <= 9998:
                self.add_error(field, "请选择 1900 至 9998 年内可在时间轴查看的日期。")
        start, end = values.get("start_date"), values.get("deadline")
        if start and end and start > end:
            self.add_error("deadline", "截止日期不能早于开始日期。")
        return values


class TaskForm(MilestoneForm):
    class Meta(MilestoneForm.Meta):
        model = ProjectTask
        fields = ["title", "assignee", "priority", "start_date", "deadline", "milestone", "dependencies", "description"]
        field_classes = {
            "assignee": BoundedModelChoiceField,
            "milestone": BoundedModelChoiceField,
            "dependencies": BoundedModelMultipleChoiceField,
        }
        widgets = {**MilestoneForm.Meta.widgets, "dependencies": forms.CheckboxSelectMultiple}

    def __init__(self, *args, group, **kwargs):
        super().__init__(*args, group=group, **kwargs)
        for name in ("assignee", "priority", "milestone"):
            self.fields[name].widget.attrs["data-native-select"] = "true"
        assignee = self.fields["assignee"]
        assignee.queryset = plan_people(group)
        assignee.label_from_instance = _format_reviewer_label
        assignee.empty_label = "选择负责人"
        assignee.error_messages["invalid_choice"] = "请选择当前项目中有写入权限的成员。"
        milestone = self.fields["milestone"]
        milestone.queryset = ProjectMilestone.objects.filter(group=group).only("title", "status")
        if self.instance.status not in CLOSED:
            milestone.queryset = milestone.queryset.exclude(status__in=CLOSED)
        milestone.empty_label = "暂不关联里程碑"
        milestone.error_messages["invalid_choice"] = "请选择本项目中尚未关闭的里程碑。"
        deps = self.fields["dependencies"]
        deps.queryset = ProjectTask.objects.filter(group=group).exclude(pk=self.instance.pk).only("title", "status")
        if self.instance.status != ProjectTask.Status.CANCELLED:
            deps.queryset = deps.queryset.exclude(status=ProjectTask.Status.CANCELLED)
        deps.error_messages["invalid_choice"] = "请选择本项目未取消的其他任务。"
        for field in (deps, milestone):
            field.label_from_instance = lambda item: f"#{item.pk} {item.title} · {item.get_status_display()}"
        deps.help_text = "可多选。所有前置任务完成后，才能开始或完成此任务。"

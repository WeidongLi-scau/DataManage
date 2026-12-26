from django import forms

from .models import ExperimentRecord, ReadingMeeting
from .services.research import version_options


class ExperimentForm(forms.ModelForm):
    class Meta:
        model = ExperimentRecord
        fields = ("code", "dataset", "output", "commit", "environment", "parameters", "seed", "result")
        labels = {"code": "代码版本", "dataset": "数据版本", "output": "结果版本"}
        widgets = {name: forms.Textarea(attrs={"rows": 3}) for name in ("environment", "parameters", "result")}

    def __init__(self, *args, user, material, related=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [("", "选择关联版本")] + [
            (obj.current_version_id, f"{obj.title} · v{obj.current_version.version_number}") for obj in related or ()
        ]
        for name in ("code", "dataset", "output"):
            if related is not None:
                self.fields[name].choices = choices
                continue
            self.fields[name].queryset = version_options(user, material)


class MeetingForm(forms.ModelForm):
    class Meta:
        model = ReadingMeeting
        fields = ("title", "date", "presenter", "pages", "questions")
        labels = {"presenter": "导读人"}
        widgets = {
            "date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "questions": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, people, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(people, list):
            self.fields["presenter"].choices = [("", "选择导读人")] + [
                (p.pk, p.get_full_name() or p.username) for p in people
            ]
        else:
            self.fields["presenter"].queryset = people

from django import forms


class EmployeeInvitationForm(forms.Form):
    email = forms.EmailField(
        label="Correo electrónico del empleado",
        max_length=254,
        widget=forms.EmailInput(attrs={"autocomplete": "email"}),
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

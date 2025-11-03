from django.contrib import auth, messages
from django.shortcuts import redirect, render


def login(request):
    """
    View de login para o sistema médico.
    Após login bem-sucedido, redireciona para a página de upload de reconciliação.
    """
    if request.method == "POST":
        username = request.POST["username"]
        password = request.POST["password"]

        authenticate = auth.authenticate(request, username=username, password=password)
        
        if authenticate:
            auth.login(request, authenticate)
            return redirect("upload_remittance")  # Redireciona para reconciliation

        else:
            messages.info(request, 'Usuário ou Senha incorretos.')
            return redirect("login")
        
    else:
        return render(request, "login.html")


def logout(request):
    """
    View de logout que redireciona para a página de login.
    """
    auth.logout(request)
    return redirect("login")



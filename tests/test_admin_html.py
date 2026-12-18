"""Garde-fou : le JavaScript inline de la page /admin doit être syntaxiquement valide
(les sauts de ligne dans les chaînes JS cassent tout le script -> bouton Ouvrir mort)."""


def test_admin_html_js_syntaxe_valide():
    import server
    script = server.ADMIN_HTML.split("<script>")[1].split("</script>")[0]
    import esprima
    esprima.parseScript(script)  # lève une SyntaxError si le JS est cassé


def test_admin_html_echappements_connus():
    import server
    html = server.ADMIN_HTML
    # le JS doit contenir backslash-n (2 caractères), pas un vrai retour à la ligne
    assert "\\nSMTP" in html and "\\nCalDAV" in html
    assert "r\"\\Seen\"" in open("server.py").read()

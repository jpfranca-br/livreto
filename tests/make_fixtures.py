"""Builds one small test document of every supported kind under <out>/sources and a tiny website under <out>/site.

  lectures/  PDFs: text with running header/footer + closing notice, a scanned (image-only) one, a password-protected one
  books/     EPUB, DOCX (headings + table), DOC (if LibreOffice is installed), Markdown with front matter, TXT, HTML
  site/      index → a, b (+ PDF), private (disallowed by robots.txt)
"""
import io, random, shutil, subprocess, sys, zipfile
from pathlib import Path

import pymupdf

out = Path(sys.argv[1])
random.seed(7)
LEC, BOOKS, SITE = out / "sources/lectures", out / "sources/books", out / "site"
for d in (LEC, BOOKS, SITE):
    d.mkdir(parents=True, exist_ok=True)

FILL = "Esta frase fala sobre {a} e sobre {b}, mostrando como a pessoa evita sentir e se protege do que teme."


def prose(words, n=30):
    return [" ".join(FILL.format(a=random.choice(words), b=random.choice(words)) for _ in range(random.randint(3, 6))) for _ in range(n)]


def lecture_pdf(path, n, title, words, encrypt=None):
    doc = pymupdf.open()
    paras = prose(words)
    paras[-1] += " Os seguintes avisos constituem orientação para o uso do nome Pathwork® e do material de palestras."
    paras.append("Direito autoral O direito autoral do material é de propriedade exclusiva da Foundation.")
    tokens = "\n\n".join(paras).split(" ")
    pages, cur = [], []
    for t in tokens:
        cur.append(t)
        if len(cur) >= 380:
            pages.append(" ".join(cur)); cur = []
    if cur:
        pages.append(" ".join(cur))
    for i, txt in enumerate(pages, 1):
        pg = doc.new_page()
        pg.insert_text((72, 40), f"Palestra do Guia nº {n} | Página {i} de {len(pages)}", fontsize=8)
        y = 60
        if i == 1:
            pg.insert_text((72, 66), "Eva Broch Pierrakos © 1999 The Pathwork® Foundation (An Unedited Lecture)", fontsize=8)
            pg.insert_text((72, 100), title, fontsize=13)
            y = 120
        pg.insert_textbox(pymupdf.Rect(72, y, 520, 780), txt, fontsize=10, fontname="helv")
        pg.insert_text((72, 810), "© 1999 The Pathwork Foundation. Todos os direitos reservados.", fontsize=7)
    kw = {}
    if encrypt:
        kw = dict(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=encrypt, owner_pw=encrypt + "-owner")
    doc.save(path, **kw)


lecture_pdf(LEC / "PW 012 O Relacionamento Amoroso.pdf", 12, "O RELACIONAMENTO AMOROSO", ["amor", "parceiro", "intimidade", "entrega", "relacionamento"])
lecture_pdf(LEC / "PW 180 A Máscara e o Eu Inferior.pdf", 180, "A MÁSCARA", ["máscara", "eu inferior", "defesa", "culpa", "orgulho"])
lecture_pdf(LEC / "PW 200 O Eu Superior.pdf", 200, "O EU SUPERIOR", ["eu superior", "verdade", "centro", "realidade"], encrypt="segredo")

# scanned: render a text page to an image and put only the image in a new PDF
src = pymupdf.open()
pg = src.new_page()
pg.insert_textbox(pymupdf.Rect(60, 60, 540, 780),
                  "As forças do amor, de eros e da sexualidade.\n\nEros é a ponte entre a alma separada e o amor verdadeiro. "
                  "Quem teme a entrega foge de eros quando ele chega.\n\nA força erótica dá ao ser humano um vislumbre da união.",
                  fontsize=16, fontname="helv")
png = pg.get_pixmap(dpi=200).tobytes("png")
scan = pymupdf.open()
sp = scan.new_page()
sp.insert_image(sp.rect, stream=png)
scan.save(LEC / "PW 044 As Forças do Amor, Eros e Sexo.pdf")

# EPUB (EPUB 3, two chapters)
ep = BOOKS / "livro.epub"
with zipfile.ZipFile(ep, "w") as z:
    z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
    z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    z.writestr("OEBPS/content.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier><dc:title>O Livro da Coragem</dc:title><dc:language>pt</dc:language><meta property="dcterms:modified">2026-01-01T00:00:00Z</meta></metadata><manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/><item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="c1"/><itemref idref="c2"/></spine></package>')
    z.writestr("OEBPS/nav.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol><li><a href="c1.xhtml">Capítulo 1: O Medo</a></li><li><a href="c2.xhtml">Capítulo 2: A Coragem</a></li></ol></nav></body></html>')
    for i, (h, w) in enumerate([("Capítulo 1: O Medo", ["medo", "pânico", "fuga"]), ("Capítulo 2: A Coragem", ["coragem", "ousadia", "confiança"])], 1):
        body = "".join(f"<p>{p}</p>" for p in prose(w, 12))
        z.writestr(f"OEBPS/c{i}.xhtml", f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>{h}</title></head><body><h1>{h}</h1>{body}</body></html>')

# DOCX with title, headings and a table
import docx
d = docx.Document()
d.add_paragraph("Manual de Pagamentos", style="Title")
d.add_heading("Liquidação", level=1)
for p in prose(["liquidação", "agenda", "recebível"], 6):
    d.add_paragraph(p)
d.add_heading("Split de pagamento", level=2)
for p in prose(["split", "recebedor", "taxa"], 6):
    d.add_paragraph(p)
t = d.add_table(rows=3, cols=2)
for r, (a, b) in enumerate([("Bandeira", "Prazo"), ("Visa", "D+30"), ("Pix", "D+0")]):
    t.cell(r, 0).text, t.cell(r, 1).text = a, b
d.save(BOOKS / "manual.docx")

# DOC via LibreOffice, when available
office = shutil.which("soffice") or shutil.which("libreoffice")
if office:
    tmp = out / "tmp-doc"
    tmp.mkdir(exist_ok=True)
    dd = docx.Document()
    for p in prose(["contrato", "cláusula", "rescisão"], 8):
        dd.add_paragraph(p)
    dd.save(tmp / "contrato.docx")
    subprocess.run([office, "--headless", "--convert-to", "doc", "--outdir", str(BOOKS), str(tmp / "contrato.docx")],
                   capture_output=True, timeout=300)
    shutil.rmtree(tmp)
    if not (BOOKS / "contrato.doc").exists():
        print("warning: LibreOffice didn't make contrato.doc", file=sys.stderr)

# Markdown, text, HTML
(BOOKS / "notas.md").write_text("---\ntitle: Notas de Estudo\n---\n\n# Ignorado como título\n\n## Imagens\n\n" +
                                "\n\n".join(prose(["imagem", "conclusão errada", "infância"], 6)) +
                                "\n\n- primeiro item da lista\n- segundo item com [link](https://x.y)\n\n```\ncódigo de exemplo\n```\n", encoding="utf-8")
(BOOKS / "diario.txt").write_text("\n\n".join(prose(["diário", "sonho", "manhã"], 5)), encoding="utf-8")
(BOOKS / "artigo.html").write_text("<html><head><title>Artigo Salvo</title></head><body><nav>menu home contato</nav><article><h1>Artigo Salvo</h1>" +
                                   "".join(f"<p>{p}</p>" for p in prose(["artigo", "leitura", "resumo"], 6)) + "</article><footer>rodapé do site</footer></body></html>", encoding="utf-8")

# website
page = lambda title, words, links="": f"<html><head><title>{title}</title></head><body><nav><a href='index.html'>Início</a></nav><main><h1>{title}</h1>" + \
    "".join(f"<p>{p}</p>" for p in prose(words, 5)) + f"{links}</main></body></html>"
(SITE / "index.html").write_text(page("Página Inicial", ["boas-vindas", "site", "conteúdo"],
                                      "<p><a href='a.html'>A</a> <a href='b.html#x'>B</a> <a href='private.html'>P</a> <a href='doc.pdf'>PDF</a> <a href='https://example.org/out'>fora</a></p>"), encoding="utf-8")
(SITE / "a.html").write_text(page("Página A sobre jardinagem", ["jardim", "rosa", "adubo"]), encoding="utf-8")
(SITE / "b.html").write_text(page("Página B sobre astronomia", ["estrela", "galáxia", "telescópio"]), encoding="utf-8")
(SITE / "private.html").write_text(page("Privada", ["segredo"]), encoding="utf-8")
(SITE / "robots.txt").write_text("User-agent: *\nDisallow: /private.html\n", encoding="utf-8")
pd = pymupdf.open(); pp = pd.new_page(); pp.insert_textbox(pymupdf.Rect(72, 72, 520, 780), "\n\n".join(prose(["relatório", "anual", "meta"], 6)), fontsize=10); pd.save(SITE / "doc.pdf")
print("fixtures ready")

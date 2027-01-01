#!/usr/bin/env python3
"""Fuentes sobre forzudos: Wikipedia, Internet Archive, Chronicling America, Open Library y Crossref."""
import argparse, gzip, hashlib, http.client, json, re, sqlite3, time, urllib.error, urllib.parse
from pathlib import Path
from recolector import pedir

LIMITE = 1931  # solo se descarga texto publicado hasta este año (dominio público en EE. UU. en 2027)
ERRORES = (RuntimeError, ValueError, OSError, http.client.HTTPException)
DATOS = Path("data/historia")

def url(base, **p):
    return base + "?" + urllib.parse.urlencode(p, doseq=True)

def patron(nombre):
    """Nombre completo: "Arthur Saxon", "Saxon, Arthur" o con una palabra en medio."""
    partes = nombre.split()
    nom, ape = re.escape(partes[0]), re.escape(partes[-1])
    return re.compile(rf"{nom}\W+(\w+\W+)?{ape}|{ape},\s*{nom}", re.I)

def sin_marcas(texto):
    return re.sub(r"\[\[/?tag\]\]", "", texto)  # loc.gov marca así las palabras buscadas

def es_relevante(ident, titulo, texto, nombres):
    """Wikipedia y Open Library se aceptan; lo demás debe nombrar a la persona completa."""
    if ident.startswith(("wiki:", "ol:")):
        return True
    claves = [n.split()[-1].lower() for n in nombres] + ["samson's system" for n in nombres if "Zass" in n]
    if ident.startswith("ia:") and any(c in titulo.lower().replace("’", "'") for c in claves):
        return True  # libro con el apellido (o "Samson") en el título
    texto = sin_marcas(texto)
    return any(patron(n).search(f"{titulo}\n{texto}") for n in nombres)

def limpiar(db):
    """Quita el ruido guardado en ejecuciones anteriores."""
    quitados = 0
    for ident, titulo, archivo in db.execute("SELECT id, titulo, archivo FROM fuentes").fetchall():
        if not archivo and not ident.startswith("doi:"):
            continue
        nombres = [n for n, in db.execute("SELECT nombre FROM menciones WHERE id=?", (ident,))]
        texto = ""
        if archivo:
            with gzip.open(archivo, "rt", encoding="utf-8") as f:
                texto = f.read()
        if not es_relevante(ident, titulo, texto, nombres):
            if archivo:
                Path(archivo).unlink(missing_ok=True)
            db.execute("DELETE FROM fuentes WHERE id=?", (ident,))
            db.execute("DELETE FROM menciones WHERE id=?", (ident,))
            quitados += 1
    db.commit()
    print(f"{quitados} fuentes irrelevantes eliminadas")

def pedir_json(u):
    return json.loads(pedir(u) or b"{}")

def archivo_ia(nombre):
    pagina = 1
    while True:
        datos = pedir_json(url("https://archive.org/advancedsearch.php",
            q=f'"{nombre}" AND mediatype:texts', rows=50, page=pagina, output="json",
            **{"fl[]": ["identifier", "title", "creator", "date"], "sort[]": "downloads desc"}))
        docs = datos.get("response", {}).get("docs", [])
        if not docs:
            return
        for d in docs:
            i = d["identifier"]
            anio = str(d.get("date", ""))[:4]
            ficha = (f"ia:{i}", str(d.get("title", "")), str(d.get("creator", "")), anio,
                     f"https://archive.org/details/{i}")
            yield ficha, (lambda i=i: texto_ia(i)) if anio.isdigit() and int(anio) <= LIMITE else None
        pagina += 1

def texto_ia(i):
    meta = pedir_json(f"https://archive.org/metadata/{i}")
    if str(meta.get("metadata", {}).get("access-restricted-item", "")).lower() == "true":
        return ""
    for f in meta.get("files", []):
        if f.get("name", "").endswith("_djvu.txt"):
            return (pedir(f"https://archive.org/download/{i}/{urllib.parse.quote(f['name'])}") or b"").decode("utf-8", "replace")
    return ""

def prensa(nombre):
    pagina = 1
    while True:
        time.sleep(4)  # loc.gov bloquea si se superan 20 peticiones por minuto
        datos = pedir_json(url("https://www.loc.gov/collections/chronicling-america/",
            qs=nombre, ops="PHRASE", dl="page", end_date="1963-12-31",
            searchType="advanced", c=50, sp=pagina, fo="json"))
        resultados = datos.get("results", [])
        for r in resultados:
            u = r.get("url") or r.get("id")
            if u:
                ficha = (f"prensa:{u.split('&q=')[0]}", str(r.get("title", "")), "", str(r.get("date", ""))[:4], u)
                anio = ficha[3]
                yield ficha, (lambda u=u: texto_prensa(u, nombre)) if anio.isdigit() and int(anio) <= LIMITE else None
        if not resultados or not datos.get("pagination", {}).get("next"):
            return
        pagina += 1

def buscar_clave(x, clave):
    if isinstance(x, dict):
        if x.get(clave):
            return x[clave]
        x = list(x.values())
    if isinstance(x, list):
        for v in x:
            r = buscar_clave(v, clave)
            if r:
                return r
    return None

def texto_prensa(u, nombre):
    """Guarda solo los fragmentos de la página que rodean al nombre."""
    time.sleep(4)
    datos = pedir_json(u + ("&" if "?" in u else "?") + "fo=json")
    texto = buscar_clave(datos, "full_text")
    if not texto and (servicio := buscar_clave(datos, "fulltext_file")):
        time.sleep(4)
        texto = buscar_clave(pedir_json(servicio), "full_text")
    if not isinstance(texto, str):
        return ""
    texto = sin_marcas(texto)
    apellido = re.escape(nombre.split()[-1])
    trozos, fin = [], 0
    for m in re.finditer(apellido, texto, re.I):
        if m.start() >= fin:
            fin = m.end() + 1500
            trozos.append(texto[max(0, m.start() - 1500):fin])
    return "\n[...]\n".join(trozos)

def libros(nombre):
    """Catálogo de Open Library: libros y biografías de cualquier fecha (sin texto)."""
    datos = pedir_json(url("https://openlibrary.org/search.json", q=f'"{nombre}"', limit=100,
                           fields="key,title,author_name,first_publish_year"))
    for d in datos.get("docs", []):
        yield (f"ol:{d.get('key')}", str(d.get("title", "")), ", ".join(d.get("author_name", [])),
               str(d.get("first_publish_year", "")), f"https://openlibrary.org{d.get('key')}"), None

def articulos(nombre):
    """Catálogo de Crossref: artículos que llevan el nombre en sus datos (sin texto)."""
    datos = pedir_json(url("https://api.crossref.org/works", rows=100, **{"query.bibliographic": f'"{nombre}"'}))
    for d in datos.get("message", {}).get("items", []):
        titulo = " ".join(d.get("title", []))
        if not patron(nombre).search(titulo):
            continue
        anio = str((d.get("issued", {}).get("date-parts") or [[""]])[0][0])
        autor = ", ".join(a.get("family", "") for a in d.get("author", []))
        yield (f"doi:{d['DOI']}", titulo, autor, anio, f"https://doi.org/{d['DOI']}"), None

def wikipedia(nombre):
    """Artículo en varios idiomas (licencia CC BY-SA), útil para orientarse y seguir sus referencias."""
    def consulta(idioma, **p):
        time.sleep(1)
        datos = pedir_json(url(f"https://{idioma}.wikipedia.org/w/api.php", action="query",
                               format="json", formatversion=2, redirects=1, **p))
        return (datos.get("query", {}).get("pages") or [{}])[0]
    enlaces = consulta("en", titles=nombre, prop="langlinks", lllimit=500).get("langlinks", [])
    idiomas = [("en", nombre)] + [(e["lang"], e["title"]) for e in enlaces
                                  if e["lang"] in ("de", "fr", "es", "ru", "et", "pl", "ca")]
    for idioma, titulo in idiomas:
        ficha = (f"wiki:{idioma}:{titulo}", titulo, "Wikipedia", "",
                 f"https://{idioma}.wikipedia.org/wiki/{urllib.parse.quote(titulo.replace(' ', '_'))}")
        yield ficha, lambda i=idioma, t=titulo: consulta(i, titles=t, prop="extracts", explaintext=1).get("extract", "")

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--minutos", type=float, default=60)
    args = ap.parse_args()
    nombres = json.loads(Path(__file__).with_name("nombres_historia.json").read_text(encoding="utf-8"))
    (DATOS / "textos").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATOS / "historia.db")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS fuentes(id TEXT PRIMARY KEY, titulo TEXT, autor TEXT, anio TEXT, url TEXT, archivo TEXT);
      CREATE TABLE IF NOT EXISTS menciones(id TEXT, nombre TEXT, UNIQUE(id, nombre));""")
    limpiar(db)

    pendientes = [(n, f(n)) for n in nombres for f in (wikipedia, archivo_ia, prensa, libros, articulos)]
    fin = time.monotonic() + args.minutos * 60
    textos = fichas = 0
    while pendientes and time.monotonic() < fin:
        for par in list(pendientes):
            if time.monotonic() >= fin:
                break
            nombre, pasos = par
            try:
                ficha, descargar = next(pasos)
            except StopIteration:
                pendientes.remove(par)
                continue
            except ERRORES as e:
                print(f"{nombre}: búsqueda interrumpida ({e})")
                pendientes.remove(par)
                continue
            db.execute("INSERT OR IGNORE INTO menciones VALUES(?,?)", (ficha[0], nombre))
            previa = db.execute("SELECT archivo FROM fuentes WHERE id=?", (ficha[0],)).fetchone()
            if not previa:
                db.execute("INSERT INTO fuentes VALUES(?,?,?,?,?,NULL)", ficha)
                fichas += 1
            if descargar and not (previa and previa[0]):
                try:
                    texto = descargar()
                    if texto and es_relevante(ficha[0], ficha[1], texto, [nombre]):
                        ruta = DATOS / "textos" / (hashlib.sha1(ficha[0].encode()).hexdigest()[:16] + ".txt.gz")
                        with gzip.open(ruta, "wt", encoding="utf-8") as f:
                            f.write(texto)
                        db.execute("UPDATE fuentes SET archivo=? WHERE id=?", (ruta.as_posix(), ficha[0]))
                        textos += 1
                except ERRORES as e:
                    print(f"  omitido {ficha[4]}: {e}")
            db.commit()
    print(f"{fichas} fichas nuevas, {textos} textos descargados")

if __name__ == "__main__":
    main()

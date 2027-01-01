#!/usr/bin/env python3
"""Descarga estudios de acceso abierto de Europe PMC. Solo usa la librería estándar."""
import argparse, gzip, http.client, json, re, sqlite3, time
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

API = "https://www.ebi.ac.uk/europepmc/webservices/rest"
DATOS = Path("datos")
DISENOS = ("meta-analysis", "systematic review", "randomized controlled trial")

# El título o el resumen debe tratar además de fuerza, músculo o deporte
FOCO = ('"muscle strength" OR "muscular strength" OR "strength training" OR "resistance training" OR '
        '"resistance exercise" OR hypertrophy OR "muscle power" OR athletes OR sport OR sports OR players OR '
        '"bench press" OR squat OR weightlifting OR "anterior cruciate ligament"')

# No se descarta "training protocols": solo estudios sin resultados y erratas
SIN_RESULTADOS = re.compile(
    r"(study|trial|review|research|analysis)\s+protocol|protocol\s+(for|of)\s+(a|an|the)\s.*(trial|study|review)|"
    r"[:.\u2014-]\s*(a\s+)?protocol\b|^protocol\b|^(correction|corrigendum|erratum)\b", re.I)

def sin_resultados(titulo, tipos):
    return bool(SIN_RESULTADOS.search(titulo or "")) or "protocol" in (tipos or "").lower()

def humano_exploratorio(r):
    """En humanos, sin los diseños del núcleo y sin cartas, editoriales ni retractados."""
    mesh = {m.get("descriptorName") for m in r.get("meshHeadingList", {}).get("meshHeading", [])}
    tipos = {t.lower() for t in r.get("pubTypeList", {}).get("pubType", [])}
    fuera = set(DISENOS) | {"retracted publication", "editorial", "letter", "comment", "news"}
    return "Humans" in mesh and not mesh & {"Mice", "Rats"} and not tipos & fuera

def limpiar(db):
    """Borra protocolos y erratas descargados en ejecuciones anteriores."""
    fuera = [(p, a) for p, t, tp, a in db.execute("SELECT pmcid, titulo, tipo, archivo FROM estudios")
             if sin_resultados(t, tp)]
    for pmcid, archivo in fuera:
        Path(archivo).unlink(missing_ok=True)
        db.execute("DELETE FROM estudios WHERE pmcid=?", (pmcid,))
        db.execute("DELETE FROM temas WHERE pmcid=?", (pmcid,))
    db.commit()
    print(f"{len(fuera)} protocolos o erratas eliminados")

# Para la capa exploratoria: más amplio que FOCO, pero siempre ligado a ejercicio o aparato locomotor
FOCO_EXPL = ('"skeletal muscle" OR "resistance exercise" OR "resistance training" OR "exercise training" OR '
             '"physical exercise" OR "muscle strength" OR tendon OR biomechanics OR athletes OR sports OR '
             '"maximal oxygen uptake" OR "exercise capacity" OR cycling OR running')

def fiable_en_humanos(r):
    """Descriptor MeSH 'Humans', diseño fuerte y sin retractar."""
    mesh = {m.get("descriptorName") for m in r.get("meshHeadingList", {}).get("meshHeading", [])}
    tipos = {t.lower() for t in r.get("pubTypeList", {}).get("pubType", [])}
    return "Humans" in mesh and bool(tipos & set(DISENOS)) and "retracted publication" not in tipos

def pedir(url, intentos=5):
    motivo = ""
    for intento in range(intentos):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "recolector-fuerza/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code != 429 and e.code < 500:
                raise
            motivo = f"HTTP {e.code}"
        except (OSError, http.client.HTTPException) as e:  # incluye descargas cortadas
            motivo = str(e)
        if intento < intentos - 1:
            time.sleep(2 ** intento)
    raise RuntimeError(f"Sin respuesta ({motivo}): {url}")

NCBI = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

def obtener_texto(pmcid):
    """Prueba Europe PMC y, si falla o no trae texto, PubMed Central (NCBI)."""
    fuentes = (f"{API}/{pmcid}/fullTextXML",
               f"{NCBI}?db=pmc&id={pmcid.removeprefix('PMC')}&tool=recolector-fuerza")
    errores = []
    for url in fuentes:
        time.sleep(0.4)  # NCBI admite 3 peticiones por segundo sin clave
        try:
            xml = pedir(url, intentos=2)
            texto = texto_plano(xml) if xml else ""
            if texto:
                return texto
        except (ET.ParseError, RuntimeError, urllib.error.HTTPError) as e:
            errores.append(str(e))
    if errores:
        print(f"  omitido {pmcid}: " + " / ".join(errores))
    return ""

def buscar(consulta):
    cursor = "*"
    while True:
        params = urllib.parse.urlencode({
            "query": consulta, "format": "json", "resultType": "core",
            "pageSize": 100, "cursorMark": cursor, "sort": "CITED desc"})
        data = json.loads(pedir(f"{API}/search?{params}"))
        yield data.get("hitCount", 0), data.get("resultList", {}).get("result", [])
        siguiente = data.get("nextCursorMark")
        if not siguiente or siguiente == cursor:
            return
        cursor = siguiente

def limpio(e):
    return " ".join("".join(e.itertext()).split())

def tabla(t):
    partes = [limpio(e) for e in t if e.tag in ("label", "caption")]
    partes += [" | ".join(limpio(c) for c in fila if c.tag in ("th", "td")) for fila in t.iter("tr")]
    partes += [limpio(e) for e in t if e.tag == "table-wrap-foot"]
    return "\n".join(x for x in partes if x)

def texto_plano(xml):
    raiz = ET.fromstring(xml)
    for salto in raiz.iter("break"):  # sin esto, "12<break/>12" queda "1212"
        salto.tail = " / " + (salto.tail or "")
    cuerpo = raiz.find(".//body")
    if cuerpo is None:
        return ""
    trozos = []
    def recorrer(e):
        if e.tag == "table-wrap":
            return
        if e.tag in ("title", "p"):
            # El texto del párrafo, sin repetir las tablas que contenga
            copia = ET.fromstring(ET.tostring(e))
            for padre in list(copia.iter()):
                for hijo in list(padre):
                    if hijo.tag == "table-wrap":
                        padre.remove(hijo)
            trozos.append(limpio(copia))
        else:
            for hijo in e:
                recorrer(hijo)
    recorrer(cuerpo)
    if not any(trozos):
        return ""
    trozos += [tabla(t) for t in raiz.iter("table-wrap")]
    return "\n\n".join(t for t in trozos if t)

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--minutos", type=float, default=60, help="duración de la descarga")
    ap.add_argument("--tema", help="descargar solo un tema de temas.json")
    ap.add_argument("--contar", action="store_true", help="solo contar resultados")
    ap.add_argument("--nivel", choices=("nucleo", "exploratoria"), default="nucleo")
    ap.add_argument("--temas", default="temas.json", help="archivo de temas")
    ap.add_argument("--datos", default="datos", help="carpeta donde guardar")
    args = ap.parse_args()
    global DATOS
    DATOS = Path(args.datos)
    exploratoria = args.nivel == "exploratoria"
    filtro = humano_exploratorio if exploratoria else fiable_en_humanos

    temas = json.loads(Path(__file__).with_name(args.temas).read_text(encoding="utf-8"))
    if args.tema:
        if args.tema not in temas:
            ap.error("tema desconocido. Opciones: " + ", ".join(temas))
        temas = {args.tema: temas[args.tema]}

    (DATOS / "textos").mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATOS / "estudios.db")
    db.executescript("""
      CREATE TABLE IF NOT EXISTS estudios(pmcid TEXT PRIMARY KEY, doi TEXT, titulo TEXT,
        anio TEXT, revista TEXT, tipo TEXT, licencia TEXT, citas INTEGER, resumen TEXT, archivo TEXT);
      CREATE TABLE IF NOT EXISTS temas(pmcid TEXT, tema TEXT, UNIQUE(pmcid, tema));""")
    limpiar(db)

    def recorrer_tema(tema, q):
        consulta = f"(TITLE:({q}) OR ABSTRACT:({q})) AND OPEN_ACCESS:Y AND IN_EPMC:Y"
        if tema == "historia":  # solo el título: en el resumen entra "historia clínica"
            consulta = f"TITLE:({q}) AND OPEN_ACCESS:Y AND IN_EPMC:Y"
        elif exploratoria:
            diseno = " OR ".join(f'PUB_TYPE:"{d}"' for d in DISENOS)
            consulta += f' NOT ({diseno}) AND (TITLE:({FOCO_EXPL}) OR ABSTRACT:({FOCO_EXPL}))'
        else:
            diseno = " OR ".join(f'PUB_TYPE:"{d}"' for d in DISENOS)
            consulta += f' AND ({diseno}) NOT PUB_TYPE:"retracted publication"'
            consulta += f" AND (TITLE:({FOCO}) OR ABSTRACT:({FOCO}))"
        for total, resultados in buscar(consulta):
            if args.contar:
                print(f"{tema}: {total}")
                return
            for r in resultados:
                yield guardar(tema, r)

    def guardar(tema, r):
        pmcid = r.get("pmcid")
        if not pmcid or (tema != "historia" and not filtro(r)):
            return 0
        if sin_resultados(r.get("title"), "; ".join(r.get("pubTypeList", {}).get("pubType", []))):
            return 0
        db.execute("INSERT OR IGNORE INTO temas VALUES(?,?)", (pmcid, tema))
        db.commit()
        if db.execute("SELECT 1 FROM estudios WHERE pmcid=?", (pmcid,)).fetchone():
            return 0
        texto = obtener_texto(pmcid)
        if not texto:
            return 0
        archivo = DATOS / "textos" / f"{pmcid}.txt.gz"
        with gzip.open(archivo, "wt", encoding="utf-8") as f:
            f.write(texto)
        db.execute("INSERT INTO estudios VALUES(?,?,?,?,?,?,?,?,?,?)", (
            pmcid, r.get("doi"), r.get("title"), r.get("pubYear"),
            r.get("journalInfo", {}).get("journal", {}).get("title"),
            "; ".join(r.get("pubTypeList", {}).get("pubType", [])),
            r.get("license"), r.get("citedByCount", 0), r.get("abstractText"),
            archivo.as_posix()))
        db.commit()
        return 1

    # Un artículo de cada tema por turno, para repartir el tiempo
    pendientes = {t: recorrer_tema(t, q) for t, q in temas.items()}
    fin = time.monotonic() + args.minutos * 60
    nuevos = 0
    try:
        while pendientes and (args.contar or time.monotonic() < fin):
            for tema, pasos in list(pendientes.items()):
                if not args.contar and time.monotonic() >= fin:
                    break
                try:
                    nuevos += next(pasos)
                except StopIteration:
                    del pendientes[tema]
                except (RuntimeError, ValueError, urllib.error.HTTPError) as e:
                    print(f"{tema}: búsqueda interrumpida ({e})")
                    del pendientes[tema]
    except KeyboardInterrupt:
        print("Detenido por el usuario.")
    if not args.contar:
        print(f"{nuevos} artículos nuevos")

if __name__ == "__main__":
    main()

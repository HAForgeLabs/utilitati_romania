# Utilități România

Integrare unificată pentru Home Assistant care centralizează utilitățile din România într-o singură experiență coerentă.

Permite gestionarea facturilor, notificărilor și transmiterii indexului direct din Home Assistant, indiferent de furnizor.

---

## Noutăți în v1.19.12

- ENGIE: atributele facturilor includ exclusiv câmpurile necesare (identificator factură, date, sume, monedă și stare), nu răspunsurile brute ale portalului.
- Serviciul `submit_reading`: parametrul `entry_id` este declarat obligatoriu în interfața Home Assistant, conform validării existente.

---

## Noutăți în v1.19.11

- Transmiterea indexului identifică entitățile după contract și registrul Home Assistant, inclusiv după redenumirea ID-ului entității.
- e-bloc.ro: remedierea declarării numărului de persoane după modificările portalului, cu token CSRF și reautentificare controlată.
- Remedieri pentru confidențialitate, migrarea entităților Orange, reautentificare și gestionarea fusului orar; actualizarea disponibilității furnizorilor la configurare.
- Curățarea referințelor de traducere pentru hassfest și sincronizarea versiunii din integrare, card și panou.
- Arhiva HACS este construită fără teste locale și fișiere temporare.

Verificări locale pe beta 2: restart Home Assistant, date disponibile la furnizorii configurați, istoric păstrat, declarare număr persoane e-bloc.ro și transmitere index E.ON după redenumirea ID-ului, ambele confirmate în portalurile furnizorilor. Verificările offline nu înlocuiesc testarea live a fiecărui furnizor.

---

## Funcționalități

- Facturi centralizate pentru mai mulți furnizori
- Suport multi-locație și multi-contract
- Card Lovelace dedicat
- Notificări automate pentru:
  - facturi noi
  - deschiderea perioadei de transmitere index
- Transmitere index direct din dashboard
- Detectare automată a perioadelor de citire
- Deschidere rapidă a aplicațiilor furnizorilor
- Grupare facturi pe locații
- Actualizare manuală a datelor
- Marcare manuală a facturilor ca plătite
- Sistem integrat de licențiere
- Integrare nativă Home Assistant

---

## Interfață

### Card facturi utilități

![Card facturi](./docs/card.png)

---

### Integrarea în Home Assistant

![Integrare](./docs/integrare.png)

---

### Device & administrare

![Administrare](./docs/integrare2.png)

---

## Furnizori suportați

- Apa Nova București
- Apă Alba (Apa CTTA)
- Apă Brașov
- Apă Canal Galați
- Apă Canal Sibiu
- Aquatim
- Compania de Apă Arad
- Compania de Apă Oradea
- Comprest
- Digi România
- Distributie Energie Oltenia
- Distribuție Energie Electrică România
- e-bloc.ro
- E.ON România
- ENGIE România
- Hidro Prahova
- Hidroelectrica
- myElectrica
- Nova Power & Gas
- Orange
- Polaris
- PPC Energie
- Premier Energy
- RER Vest
- Retele Electrice Romania
- RETIM
- YellowGrid

Lista furnizorilor este în continuă extindere.

---

## Instalare

### Instalare prin Marketplace (Home Assistant 2026.11+)

[![Deschide Utilități România în Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=HAForgeLabs&repository=utilitati_romania&category=integration)

1. Deschide Home Assistant și accesează **Settings → Marketplace** (Setări → Marketplace).
2. Selectează **Add from link** (Adaugă prin link) și introdu:

   `https://github.com/HAForgeLabs/utilitati_romania`

3. Conectează contul GitHub dacă ți se solicită. Confirmă adăugarea repository-ului (categoria Integration, dacă este necesar).
4. Deschide pagina integrării și selectează **Install**. Urmează instrucțiunile afișate.
5. Dacă Home Assistant solicită o repornire, repornește-l. Apoi accesează **Settings → Devices & Services → Add Integration** și caută **Utilități România**.

Dacă integrarea a fost deja instalată prin HACS, Marketplace preia instalarea la actualizarea Home Assistant; nu este necesară reinstalarea. După includerea în catalogul public, integrarea se va putea găsi direct și prin căutare.

### Instalare prin HACS (Home Assistant 2026.10 și anterior)

1. Deschide HACS
2. Accesează `Integrations`
3. Adaugă repository-ul custom:

   `https://github.com/HAForgeLabs/utilitati_romania`

4. Instalează integrarea
5. Restart Home Assistant

---

## Configurare

1. Accesează `Settings → Devices & Services`
2. Selectează `Add Integration`
3. Caută `Utilități România`

---

## Card Lovelace

```yaml
type: custom:utilitati-romania-facturi-card
```

---

## Funcții importante

### Transmitere index

Integrarea detectează automat perioadele active de transmitere și permite trimiterea indexului direct din card.

---

### Notificări automate

Sunt generate notificări pentru:

- emiterea unor facturi noi
- deschiderea perioadelor de transmitere index

---

### Grupare facturi

Mai multe contracte sau locații pot fi grupate manual astfel încât facturile aferente aceleiași locații să fie afișate împreună.

Configurarea se face din device-ul `Grupare facturi`.

---

### Deschidere aplicații furnizori

Integrarea poate deschide direct aplicațiile mobile ale furnizorilor compatibili din Home Assistant.

---

## Licențiere

Integrarea include:

- trial gratuit 90 zile
- licență lifetime

După expirarea perioadei trial, actualizarea datelor de la furnizori este oprită până la activarea unei licențe valide. Configurările și istoricul existent nu sunt șterse.

### Date transmise pentru validarea licenței

Integrarea contactează prin HTTPS serverul de licențiere `https://license-api.marius-onitiu.workers.dev/v2/validate` la configurare, pornire sau actualizarea furnizorilor și la solicitarea manuală de verificare. Rezultatul este reutilizat local timp de 24 de ore, inclusiv după repornire. O cheie de licență nouă, introdusă explicit, poate fi validată imediat. Încercările eșuate sunt de asemenea limitate la una la 24 de ore pentru aceeași cheie.

Se transmit numai: cheia de licență (sau `TRIAL`), identificatorul produsului, versiunea fingerprint-ului (2), hash-ul SHA-256 derivat din identificatorul persistent al instalării Home Assistant și hash-ul legacy SHA-256 derivat din directorul de configurare, numele locației și URL-urile Home Assistant, necesar pentru compatibilitate cu activările mai vechi. Nu se transmit username-ul sau parola furnizorului, facturile ori datele de consum. Cheia introdusă este ținută temporar în memorie până la aplicare (maximum cinci minute); cheia validată este stocată local pentru funcționarea licenței. Durata trialului rămâne 90 de zile.

---

## Susține proiectul

Dacă integrarea îți este utilă și dorești să susții dezvoltarea și mentenanța proiectului:

`https://buymeacoffee.com/haforgelabs`

---

## Atribuire și componente derivate

Această integrare reprezintă un proiect unificat și refactorizat pentru Home Assistant, dezvoltat pentru a integra mai mulți furnizori de utilități din România într-o singură integrare coerentă.

Anumite componente, în special logica de comunicare API pentru unii furnizori, sunt derivate sau inspirate din proiecte open-source publicate în contul GitHub cnecrea sub licență MIT (atribuirea și notificările de copyright către Cristian Necrea sunt păstrate în [NOTICE](./NOTICE) și [LICENSE](./LICENSE)):

- https://github.com/cnecrea/eonromania
- https://github.com/cnecrea/hidroelectrica
- https://github.com/cnecrea/myelectrica

Componentele derivate din aceste proiecte sunt utilizate cu respectarea licenței MIT, inclusiv prin păstrarea notificărilor de copyright în fișierele relevante.

Restul integrării, inclusiv:

- arhitectura unificată
- agregarea furnizorilor
- cardul Lovelace
- logica de notificări
- administrarea integrării
- gruparea facturilor
- sistemul de licențiere
- integrarea e-bloc.ro
- interfața și funcționalitățile specifice proiectului

reprezintă contribuții proprii ale proiectului Utilități România.

---

## Certificate TLS

Pentru portalul Apă Canal Galați, integrarea completează lanțul TLS cu intermediarul public [Sectigo Public Server Authentication CA OV R36](https://crt.sh/?id=4267304698), conform [listei oficiale Sectigo](https://www.sectigo.com/knowledge-base/detail/Sectigo-Public-Intermediates-and-Roots). Verificarea numelui gazdei, valabilității și lanțului până la rădăcinile de încredere rămâne activă.

## Disclaimer

Integrare neoficială pentru Home Assistant.

Nu este afiliată, susținută sau aprobată oficial de furnizorii integrați.

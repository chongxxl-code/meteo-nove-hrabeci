# Stabilizace 2.1 — etapa 1

Implementace k následnému schválení, 13. 12. 2026. Větev `stabilizace/2.1-etapa-1` vychází z `9e91d61362c59b1c126e4e4ba6bd468fe291e7b2`. Proti auditovanému stavu se před zahájením změnil pouze denní soubor HDO, nikoli opravovaný kód. Produkce nebyla nasazena. Změna neobsahuje žádný soubor `data/`, žádný povel zařízení ani změnu regulace.

## Provedené opravy

| Nález | Výsledek etapy |
|---|---|
| F02 | Čtení EMOS má nejvýše tři pokusy při 429, 5xx, timeoutu a síťové chybě; exponenciální čekání s jitterem a respektováním `Retry-After`. Dlouhé čekání odloží další cyklus. Autorizace a limit relace se odlišují. Přihlašovací požadavek se automaticky neopakuje; přechodná chyba nezahazuje platné SID. |
| F03 | Chybějící či neplatná konfigurace selže. Uchovává se poslední úspěch i chyba. Návrat 75 se zveřejní před ukončením; 76 před pokračováním. Git publikace má vlastní výsledek, čas a kategorii chyby; konflikt nevyvolá nové přihlášení či sběr. |
| F04 | `measured_at` pochází z doložené DP24 události odpovídající cloudové hodnotě. Pokud čas nelze doložit, je `null`. Čas kontroly jej nenahrazuje. |
| F05 | Hlavní stránka, interiér, panel zdraví, rizika a podmínění aktuálních modelových tvrzení používají stejný kontrakt. Stáří se přepočítá každých 30 sekund bez sítě. Poslední teplota zůstává viditelná s časem; zastaralý stav nedává ujištění o bezpečí objektu. |
| F08 | Cloudová historie se stránkuje, hlásí neúplnost a detekuje opakovanou stránku. Překryv a deduplikace umožňují bezpečné opakování. |
| F09 | Heartbeat se odvozuje od posledního skutečně archivovaného snapshotu, i po restartu. Při sedmiminutovém cyklu a limitu 30 minut přibude konstantní snapshot obvykle po 35 minutách. |
| F01 | Přidána minimální diagnostika; kontinuita plánování zatím opravena není. |
| F07 | Nový provozní kontrakt používá UTC; zobrazení a denní členění používá `Europe/Prague`. Historické formáty se hromadně nepřepisují. |

Společná politika je v `config/indoor-state-policy.json`; její Python a JavaScript vyhodnocení porovnává společný regresní test. Stav je **Aktuální** do 20 minut doloženého měření, úspěšného sběru a získání dat. Poté je **Zpožděné**. Chybějící pokus nebo nepřetržité neúspěchy přes 45 minut znamenají **Výpadek sběru**. **Potvrzené odpojení zařízení** vyžaduje čerstvou explicitní informaci cloudu; stará informace nezůstává trvale „offline“. Neznámý čas znamená **Neověřeno**, závažná chyba **Chyba**. Stavy zařízení, sběru, měření a publikace zůstávají samostatně dostupné.

## Časy a diagnostika

| Pole | Přesný význam |
|---|---|
| `indoor-latest.measured_at` | Čas zdrojové události teploty, případně neznámý. |
| `indoor-latest.fetched_at` | Čas získání aktuální cloudové odpovědi. |
| `indoor-collector-status.last_attempt_at` | Začátek posledního pokusu, včetně odloženého pokusu. |
| `indoor-collector-status.last_success_at` | Dokončení posledního úspěšného získání a místního uložení dat. |
| `indoor-publication-status.last_success_at` | Potvrzený úspěšný Git push; není to potvrzení dokončeného Pages deploymentu. |

Potvrzení publikace vzniká až po úspěšném pushi. Do veřejných dat cestuje následující publikací, obvykle za jeden cyklus; tento odstup je uveden i v UI. Není předem vymyšlen čas úspěchu právě probíhajícího pushnutí. Při výpadku publikace se její nový chybový stav samozřejmě nemůže ihned objevit na neaktualizovaném webu; otevřený web samostatně degraduje podle stáří.

`indoor-session-status.json` drží aktuální a nejvýše osm předchozích relací: ID běhu/pokusu, start a konec, důvod ukončení, úspěšné/neúspěšné cykly, počet výsledků publikace, poslední doložené měření a bezpečné kategorie chyb. Eviduje také konec předchozí relace a navazující mezeru. Zvlášť ukládá vytvoření workflow, start jobu a start sběrného procesu po checkoutu. Nepřisuzuje doložené mezery automaticky frontě runnerů: nezávislé ověření uvádí u pěti incidentů start jobu již 2–3 sekundy po vytvoření runu. Referenční dostupnost z auditu zůstává 48,79 % času do 30 minut od živého commitu za sedm dní; tato etapa ještě neměří její zlepšení.

Při tvrdém ukončení runneru může konec relace zůstat neznámý; nevyrábí se domnělý konec ani přesná navazující mezera. Logy GitHubu a jeho metadata zůstávají doplňujícím důkazem. Dosud nepublikovaná data drží opakované pokusy v rámci procesu; zánik celého runneru je může ztratit. Cloudový překryv obnoví dostupnou historii, nikoli každý krátký požadavek DP32.

## Ověření a provozní dopad

58 Python testů prošlo: všech 20 původních a 38 nových. Prošlo také 9 JavaScript testů. Pokryty jsou 503, 429/Retry-After, timeout, autorizace, neplatná odpověď, konfigurace, 75/76, konstantní teplota, šestihodinový výpadek i obnovení, otevřená stránka bez refresh, stránkování, oba přechody času, zachování archivu, přerušení zápisu a skutečný konflikt dvou izolovaných Git klientů. Kontrola syntaxe všech 50 YAML workflow potvrdila 49 chráněných produkčních jobů. `git diff --check` prošel; `data/` beze změn.

```text
python -m unittest discover -s tests -v
node --test tests/indoor-state.test.cjs
```

Vizuálně ověřen desktop 1440 × 1000 a mobil 390 × 844 na místním náhledu s označenými simulovanými daty. Aktuální i šest hodin staré hodnoty, interiér a rizika: bez pozorovaných chyb konzole a vodorovného přesahu. Produkční EMOS se k testům nepoužil. Vzdálené GitHub CI nebylo spuštěno; větev zatím není pushnuta. Připravené CI používá pouze čtení repozitáře, žádná tajemství, nejvýše deset minut a izolované testy.

Žádná nová služba ani placený prostředek. Cron, 44 cyklů, sedmiminutové čekání, standardní runner a obvyklé opětovné použití SID zůstávají. Přihlášení je omezeno nejvýše na dva pokusy za relaci s patnáctiminutovým odstupem. Zdravé čtení nemá navíc retry; při přechodné chybě nejvýše dva. Historie má limit osm stran na okno a přizná překročení limitu. Diagnostika přidá dvě čtení GitHub API a jeden závěrečný metadatový commit za relaci. Nezavádí se pravidelné archivování CI artefaktů ani nová cache. Publikační/deploy kadence zůstává; nové diagnostické souhrny jsou omezené počtem relací, jejich Git historie však přirozeně roste. Heartbeat přidává potřebné malé archivní záznamy. V prohlížeči byl odstraněn duplicitní health skript a zbytečný fallback na celou historii při čtení aktuální teploty.

Standardní GitHub runnery pro veřejný repozitář zůstávají podle [aktuálních pravidel GitHubu](https://docs.github.com/en/billing/concepts/product-billing/github-actions) zdarma. Rozpočtové limity účtu, placené přepínače ani sdílené zdroje jiných projektů se nemění. Podmínkou zůstává veřejný repozitář a standardní runner.

Zbývá provozní ověření skutečného schématu odpovědí EMOS po schválení nasazení, případná neznámá či stará zdrojová časová značka a omezení GitHub plánovače. Starý archiv ponechává své původní nejednoznačnosti. F06, úplný DP32 backfill, fyzická bezpečnost všech místností, optimalizace deploymentů a dělení velké historie nejsou touto etapou vyřešeny. Ruční starší generátory celého UI (`apply-alerts-ui` apod.) se nemají spouštět bez kontroly diffu: mohou obnovit staré šablony.

## Nasazení a návrat — až po samostatném schválení

1. Přenést vývojový commit do review větve nad aktuálním `main`, znovu spustit testy a zkontrolovat, že diff neobsahuje `data/`. Zaznamenat předchozí produkční SHA. Neobnovovat staré datové soubory z této vývojové větve.
2. V řízeném okně pozastavit spouštění indoor workflow, nechat aktivní relaci doběhnout a odstranit staré čekající indoor běhy. Zamezit smíchání starého dlouhého orchestru s novým kódem během jeho opakovaných checkoutů. Ostatní zdroje nemusí přerušovat sběr.
3. Sloučit pouze ověřenou změnu a znovu povolit indoor workflow. Pokud bylo při merge povolené, změna kódu odpovídá jeho `push` filtru a automatický běh už vznikne: **nepřidávat ruční `workflow_dispatch`**. Po opětovném povolení nejprve zkontrolovat běžící, čekající i právě vytvořené indoor běhy na `main`; pokud žádný nevznikl, lze buď počkat na stávající cron, nebo jednorázově ručně spustit relaci a zaznamenat její run ID. Produkční concurrency skupina má původní název a dovolí jedinou aktivní relaci, ale dodatečný ruční běh pouze zařadí do fronty, neodstraní jej jako duplicitu. Sběrači nebyl přidán žádný dispatch vlastního workflow; existující dispatch míří pouze na Pages. Testovací větve mají oddělené skupiny a všechny produkční joby vyžadují správný repozitář i `main`.
4. Ověřit první dva cykly, publikaci skutečné chyby/úspěchu, stárnutí stránky, archivní heartbeat a první předání mezi relacemi. Bez umělého vyvolávání chyb či dalších loginů na produkčním účtu. Následně nejméně 14 dní porovnávat kontinuitu proti auditnímu základu.
5. Při nutnosti návratu obdobně zastavit předávání relací a použít `git revert` implementačního commitu, nikoli reset větve nebo obnovu adresáře `data/`. Nová pole jsou přídavná, starší čtenáři je ignorují. Znovu ověřit čerstvost webu a běh jediné relace. Návrat starého UI vrací i omezení auditu 2.0; do obnovení pravdivých indikátorů nelze považovat jeho zelené stavy za spolehlivý dohled.

## F01 — možnosti pro další etapu, zatím bez implementace

| Možnost | Přínos | Omezení |
|---|---|---|
| Explicitní předání na konci relace + současný cron jako záchrana | Malá změna, SID se používá stejně dlouho, návaznost nezávisí jen na dalším cron triggeru. | Tvrdý konec relace předání neprovede; nutná ochrana před duplicitami a sledování skutečného startu nástupce. |
| Watchdog z již existujícího nezávislého bezplatného prostředí | Může zaznamenat mezeru i tehdy, když GitHub nevytvoří run; spustí nástupce jen při prokazatelné absenci relace. | Ověřit existující sdílenou kvótu, minimální oprávnění a dvojí kontrolu běžící relace; nezavádět nový placený prostředek. |
| Kratší GitHub joby či častější cron | Jednodušší jednotlivý job a častější příležitost ke startu. | Více runner startů a loginů; samotný cron nemá garanci doručení, proto nyní není první volbou. |

Pro další etapu dává smysl nejprve ověřit explicitní předání s watchdogem, pokud se vejde do existujícího bezplatného prostředí. [GitHub dokumentuje možnost zpoždění i zahození plánovaných událostí](https://docs.github.com/en/actions/how-tos/troubleshoot-workflows); je to obecná vlastnost služby, nikoli důkaz příčiny pěti konkrétních incidentů.

## Doplňková kontrola 14. 12. 2026

Obě hlášené slabiny byly reprodukovány na commitu `472cb3897`: po neúspěšném refresh se spustil další sběr a po částečném replay po resetu `capture()` přepsal čekající snapshotový archiv neúplnou kopií. Oprava kontroluje oba výsledky refresh, před resetem atomicky zachytí data a slučuje čekající JSONL i odvozenou historii. Neúspěšný refresh zastaví další sběr; závěrečná publikace smí pokračovat až po kompletním obnovení checkoutu. Čekající data se mažou až po potvrzeném pushi, nikoli podle prázdného Git indexu.

Checkpoint čekajících veřejných souborů leží pouze v `RUNNER_TEMP/indoor-publication/pending.json` (mimo repozitář), zachovává bajty archivu a umožní obnovení při restartu procesu na témže runneru. Nezavádí placené ani vzdálené úložiště; zabírá nejvýše aktuální zachycenou sadu souborů s přibližně třetinovým navýšením kvůli base64, nepřidává historii checkpointů. Úplný zánik runneru stále není garantovaně obnovitelný mimo dostupný cloudový backfill. Nové izolované testy pokrývají kombinované chyby push/reset/replay/capture, selhání čtení, tři po sobě jdoucí Git konflikty a následné úplné obnovení bez duplicit. Původní výsledky výše patří prvnímu předání; doplňková sada má celkem 65 Python a 9 JavaScript testů.

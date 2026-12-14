# topplistor_sv

Synkar veckans topplistor till varsin spellista på ditt YouTube Music-konto:

| Lista | Källa | Spellista |
| --- | --- | --- |
| [Svensktoppen](https://www.sverigesradio.se/poddar/svensktoppen) | Sveriges Radio | **Svensktoppen** |
| [Singlar](https://sverigetopplistan.se/chart/41) (officiella singellistan, 100 låtar) | Sverigetopplistan | **Sverigetopplistan Singlar** |
| [Svenskt Topp-20](https://sverigetopplistan.se/chart/217) | Sverigetopplistan | **Sverigetopplistan Svenskt Topp-20** |
| [Heatseeker](https://sverigetopplistan.se/chart/215) (populära låtar som inte är med på Singlar) | Sverigetopplistan | **Sverigetopplistan Heatseeker** |
| [Dance](https://sverigetopplistan.se/chart/95) | Sverigetopplistan | **Sverigetopplistan Dance** |

Varje körning ersätter spellistans innehåll med veckans lista, med ettan först (eller sist, se `-r` nedan). Har spellistan redan den senaste listan händer ingenting, om du inte kör med `-f` (`--force`).

Projektet hette tidigare ytm-digilistan, men Digilistan i P3 lades ner efter listan den 31 oktober 2026 och är inte längre med. Sverigetopplistans album-, hårdrocks-, jazz-, klassiska, hiphop- och dansband/schlagerlistor är albumlistor och passar inte som spellistor, och Realtones finns inte längre.

## Krav

- Linux eller macOS med `bash`
- Python 3.10 eller senare

Allt annat (Python-paket och en Chromium-webbläsare) installeras automatiskt första gången.

## Användning

```sh
git clone https://github.com/darkvinge/topplistor_sv.git
cd topplistor_sv
./topplistor_sv.sh
```

Första gången öppnas ett Chromium-fönster på music.youtube.com. Logga in med ditt Google-konto. Skriptet märker själv när du är inloggad, stänger fönstret och synkar listan. Inloggningen sparas, så nästa gång körs allt i bakgrunden utan att något fönster öppnas.

Utan flaggor synkas alla listor. Välj listor så här, och kombinera flera om du vill:

```sh
./topplistor_sv.sh --svensktoppen                # bara Svensktoppen
./topplistor_sv.sh --singlar --svenskt-topp-20   # två av Sverigetopplistans listor
./topplistor_sv.sh --heatseeker
```

Vill du ha allt i en enda spellista slår du på **Samlat** i appen, eller kör med `--samlad`. Då skapas även spellistan **Topplistor (samlad)** med alla låtar från listorna du synkar, utan dubbletter. Listornas ettor kommer först, sedan tvåorna och så vidare, så att varje listas topp kommer tidigt. Den byggs av det listorna redan har hittat, utan egna sökningar, och följer dina blockeringar, val och Singlars topp N. I appen får den samlade listan en egen flik, **Samlat**, där du ser låtarna i spellistans ordning och vilka listor varje låt finns på, till exempel *Singlar 1 · Svenskt Topp-20 1*. Där kan du spela låtar och hela spellistan, söka, blockera och välja om, precis som i de andra flikarna. Fliken räknas fram utan anrop, så den visar direkt vad en blockering gör. Spellistan skapas direkt när du slår på den, eller när du trycker på *Spela spellistan*, utan att du behöver synka, eftersom den byggs av det listorna redan har hittat.

Med **Nya** i appen, eller `--nya`, skapas dessutom spellistan **Topplistor (veckans nya)**. Den innehåller bara låtarna som är nya sedan förra veckan på listorna du synkar, inte låtar som kommer tillbaka till en lista, och den har inga dubbletter. Den byggs utan egna sökningar. I appen har den en egen flik, **Nya**, som fungerar som Samlat, och spellistan skapas direkt när du slår på den eller spelar den. Notisen efter en automatisk synk talar också om hur många nya låtar det blev.

Med **Jul** i appen, eller `--jul`, skapas spellistan **Topplistor (jul)** med låtarna på listorna som du hoppar över julen, alltså med **Hoppa över tillfälligt** → *Över julen, till och med 6 januari*. Då slipper du jullåtarna i listornas spellistor, i Samlat och i Nya, men har ändå en spellista med de populäraste jullåtarna. Den har samma ordning som Samlat och inga dubbletter. Eftersom synken inte söker låtar som hoppas över, söker spellistan själv fram jullåtarna, en gång per låt. Blir en träff fel väljer du **Välj annan låt…** i låtens meny under fliken **Jul**. Låten hoppas fortfarande över på listorna, och versionen du valde gäller även när den kommer tillbaka efter trettonhelgen. När julen är slut och inga låtar hoppas över längre lämnas spellistan som den är till nästa jul. Jul syns bara i november, december och januari. Resten av året är knappen och fliken dolda och spellistan uppdateras inte, men inställningen sparas till nästa jul.

Vill du lyssna i samma ordning som när listan räknas ner i radio, med sista placeringen först och ettan sist, kör du med `-r` (`--radioordning`):

```sh
./topplistor_sv.sh -r
```

Ordningen gäller tills du kör utan `-r` igen, och då vänds spellistan tillbaka. Vill du alltid ha radioordning kan du spara den (se [Spara inställningar](#spara-inställningar)).

Vill du bara se veckans lista och vilka låtar som hittas, utan att ändra något på YouTube Music:

```sh
./topplistor_sv.sh --dry-run
```

### Grafiskt gränssnitt

Det finns också en app för Linux-skrivbordet, **Topplistor SV**, byggd med GTK 4 och libadwaita:

```sh
./topplistor_sv_gui.sh               # starta appen
./topplistor_sv_gui.sh --install     # lägg till Topplistor SV bland dina program
./topplistor_sv_gui.sh --help        # visa alla flaggor
```

Appen kan allt som flaggorna kan. I sidopanelen är listorna som synkas ifyllda knappar ✓. Listor som inte synkas ligger under **Ej synkat**, och ett klick flyttar en lista mellan dem. Bara listor som synkas får en flik. Singlars knapp har antalet låtar bredvid sig, till exempel `[✓ Singlar | 50]`. Alternativen *Välj själv* (som `-i`), *Ändra spellistorna direkt*, *Radioordning* och *Synka automatiskt* är kryssrutor. *Tvinga uppdatering* och *Provkörning* gäller en enda synk och finns i menyn på Synka-knappen. Varje lista har en egen flik med knappen **Synka listan**, som synkar bara den listan, även om den inte är vald i sidopanelen, och knappen **Spela spellistan**, som öppnar spellistan på YouTube Music i din webbläsare. Du söker i listan med 🔍, Ctrl+F eller genom att bara börja skriva. Matchningen sparas, så att varje låt visar sitt matchningsvärde (till exempel *100 %*, *72 %* eller *Saknas*) och vilken version den fick, även efter en omstart. Låtar som saknas eller matchar under 90 % räknas som *att granska*. Antalet står i listans rubrik och på fliken, till exempel **Singlar (2)**. Med ⚠ i huvudlisten, eller Ctrl+U, öppnas fliken **Att granska** med de låtarna från alla listor och jullåtarna, utan dubbletter och med vilka listor de ligger på. Där rättar du dem med låtens meny, och en låt du har rättat försvinner från fliken. Tryck ⚠ igen, eller byt flik, så kommer du tillbaka. Under synken visas förloppet, till exempel *Singlar · 23 av 50*, och efteråt en sammanfattning som *Singlar 3 nya · 1 att granska*, med knappen **Granska**.

Kortkommandon: Ctrl+R synkar, Ctrl+1–9 byter flik, Ctrl+F söker, Ctrl+U visar låtarna att granska från alla listor, Delete blockerar låten du står på och Ctrl+P spelar den. Alla kortkommandon visas med Ctrl+? eller *Kortkommandon* i menyn.

Varje låt har en liten omslagsbild av just den version som ligger i spellistan. Bilderna hämtas från YouTube och sparas i `~/.cache/topplistor_sv/`, så de hämtas bara en gång. Samma bilder syns i valrutan, där de gör det lättare att skilja originalet från remixer och covers. Med ▶ vid en låt lyssnar du på just den version som ligger i spellistan, eller söker efter låten om den inte har någon träff än. Varje låt syns med placering, förändring sedan förra veckan och hur väl sökträffen matchar. Med *Välj själv* öppnas en ruta där du väljer träff, söker på nytt eller hoppar över låten. Listor, radioordning och *Välj själv* sparas i samma `installningar.json` som `--spara` använder, så terminalen och appen har samma inställningar.

Första gången appen startas installeras det som behövs, som Python-paketen och webbläsaren för inloggningen. Det tar några minuter, och under tiden visar ett fönster hur det går. Om något går fel visar fönstret vad som hände och har knappen **Försök igen**. Senare starter går direkt till appen, och det som inte behövs för att visa fönstret görs i bakgrunden strax efter: inloggningen kontrolleras, statistiken och nya paketversioner hämtas, och saknas webbläsaren för inloggningen, till exempel efter en ny version av playwright, hämtas den. Synka och Logga in väntar tills den finns, och förloppet syns längst ned i sidopanelen. Saknas paketen eller är miljön trasig visas installationsfönstret igen. Appen kräver Pythons GTK-bindningar från systemet. Skriptet säger till om de saknas, och på Fedora installerar du dem med `sudo dnf install python3-gobject gtk4 libadwaita`. Ta bort appen ur programmenyn med `./topplistor_sv_gui.sh --uninstall`.

Längst ned i sidopanelen, under **YouTube Music**, ser du om du är inloggad och med vilket konto. Där loggar du in, utan att behöva synka, eller ut. Utloggningen tar bort inloggningen från datorn, men inte dina spellistor, val eller inställningar. I terminalen loggar du ut med `./topplistor_sv.sh --logga-ut`.

### Uppdatera appens paket

Appen installerar några Python-paket själv, i mappen `.venv/`: ytmusicapi, playwright och det de behöver. De uppdateras inte med `dnf` eller Flatpak, så appen kollar själv, högst en gång per dygn, om det finns nya versioner. Särskilt ytmusicapi är viktig att hålla uppdaterad, eftersom den rättas när YouTube Music ändrar något. Finns det nya versioner visas en smal banner överst i appen. Tryck **Visa** för att se versionerna, och **Uppdatera** för att uppdatera dem. Appen stängs då, ett fönster visar förloppet och appen startar igen när det är klart. **Inte nu** gömmer bannern tills appen startas nästa gång. Paket som systemet har installerat, som requests och GTK-bindningarna, rör appen inte. De uppdateras med systemet som vanligt.

Synkar du automatiskt får du också en skrivbordsnotis, en gång per ny version. I terminalen:

```sh
./topplistor_sv.sh --kolla-paket      # visa om det finns nya versioner
./topplistor_sv.sh --uppdatera-paket  # uppdatera dem
```

### Flytta till en annan dator

Dina val, blockerade artister och inställningar finns bara på datorn där du gjorde dem. För att få med dem till en annan dator väljer du **Exportera val och inställningar…** i appens meny och sparar filen, till exempel på ett USB-minne. På den andra datorn väljer du **Importera val och inställningar…**. Ett val för samma låt ersätts av det importerade, blockeringarna läggs till dem du redan har, och de importerade inställningarna ersätter dina. Inloggningen följer inte med, så du loggar in en gång på varje dator. I terminalen:

```sh
./topplistor_sv.sh --exportera topplistor.json
./topplistor_sv.sh --importera topplistor.json
```

### Automatisk synk

Slå på *Synka automatiskt* i appen, eller kör:

```sh
./topplistor_sv.sh --schemalagg      # slå på
./topplistor_sv.sh --ta-bort-schema  # stäng av
```

Synken körs då med dina sparade inställningar (listor och radioordning) av en systemd-timer för din användare, kl. 14:00 och 20:00 varje dag när datorn är igång. Precis som med anacron körs en missad körning i efterhand. Var datorn avstängd körs synken när du loggar in, och sov den körs synken när den vaknar, inom tio minuter. Har du missat flera tider blir det bara en körning, som tar alla listor som väntas. Synken körs när du är inloggad, eftersom timern tillhör ditt konto. Är nätverket inte uppe än väntar synken upp till fem minuter på det, och annars försöker den igen vid nästa tid. När du stänger av den automatiska synken tas även systemds tidsstämpel bort, så att den inte kör direkt när du slår på den igen.

De flesta körningar gör ingenting, utan att hämta något alls. Sverigetopplistan publicerar veckans listor på fredagar. Svensktoppen sänds söndagar kl. 11–13, och låtlistan är komplett först efter sändningen. En lista räknas därför som väntad först från kl. 14 den dagen, och bara tills den är synkad. Är listan inte publicerad än försöker synken igen vid nästa körning, utan att röra YouTube Music. En vanlig vecka blir det alltså bara några få hämtningar per lista.

En schemalagd synk frågar aldrig och öppnar aldrig något fönster. Osäkra träffar läggs till som vanligt, och du får en skrivbordsnotis när en spellista har uppdaterats. Har inloggningen gått ut får du en notis om att öppna appen och logga in igen.

Timern och loggen når du med `systemctl` och `journalctl`. De tillhör ditt konto, så alla kommandon behöver `--user`:

```sh
systemctl --user list-timers topplistor_sv.timer     # nästa och senaste körning
systemctl --user status topplistor_sv.service        # hur senaste körningen slutade
journalctl --user -u topplistor_sv -n 30             # de 30 senaste raderna i loggen
journalctl --user -u topplistor_sv --since today     # dagens körningar
journalctl --user -u topplistor_sv -f                # följ loggen medan den kör
systemctl --user start topplistor_sv.service         # kör en schemalagd synk direkt
```

Nästa körning ligger ofta en bit efter 14:00 eller 20:00, eftersom timern lägger till en slumpmässig fördröjning på upp till tio minuter. Står det "Ingen ny lista väntas än, inget att göra." i loggen har inga nya listor kommit sedan förra synken. Rader som "BEWARE: your OS is not officially supported by Playwright" är ofarliga varningar från Playwright om att distributionen inte är Ubuntu.

### Begränsa Singlar

Singlar har 100 låtar. Vill du bara ha till exempel topp 40 klickar du på siffran på Singlar-knappen i appens sidopanel och ändrar *Antal låtar*, eller kör:

```sh
./topplistor_sv.sh --singlar-topp 40 --spara
```

Antalet gäller låtarna i spellistan, räknat bland låtar du inte har blockerat eller hoppat över. Med två blockerade låtar bland de 40 första tas alltså låt 41 och 42 med, så att det blir 40. Förändringarna sedan förra veckan jämförs med samma placeringar. Synken söker också tio reserver under strecket, men bara säkra träffar sparas. Om du blockerar en låt med *Ändra spellistorna direkt* påslaget tar nästa reserv dess plats direkt.

### Blockera artister

Vill du aldrig ha med vissa artister, till exempel barnlåtar, blockerar du dem. Det gäller alla listor:

```sh
./topplistor_sv.sh --blockera "humlan djojj" --blockera babblarna
./topplistor_sv.sh --visa-blockerade
./topplistor_sv.sh --avblockera babblarna
```

En blockering gäller var som helst bland låtens artister, även gästartister i titeln. `humlan djojj` tar alltså både *Humlan Djojj & Josefine Götestam* och *Humlan Djojj, Staffan Götestam*. `*` står för vad som helst, till exempel `humlan*götestam`. Skiftläge och skiljetecken spelar ingen roll. Ett kort mönster kan ta fler låtar än du tänkt dig, så titta på vilka låtar som visas som blockerade.

I appen döljs blockerade och överhoppade låtar bakom en tunn rad med röda **•••** och antalet, på sina platser i listan, så att numreringen stämmer med listan. Flera blockerade låtar i följd hamnar under samma •••. Klicka på raden för att visa dem och på *Dölj* för att fälla ihop dem igen. Sökningen hittar även dolda låtar.

Blockerade låtar söks inte ens på YouTube Music, och i terminalen visas de så här:

```
  2.    x   Humlan Djojj & Josefine Götestam - Djurens Vaggvisa  (blockerad: humlan djojj)
```

I appen blockerar du från låtens meny (⋮) eller under **Blockerade artister…** i huvudmenyn (☰), där du också tar bort blockeringar.

Vill du bara blockera en enstaka låt väljer du **Blockera låten** i låtens meny, eller kör `./topplistor_sv.sh --blockera-lat "billie jean"`. Det sparas som ett val att hoppa över låten, så det syns och kan ångras under *Visa sparade val…*.

Vill du bara slippa en låt ett tag, till exempel julmusik i november, väljer du **Hoppa över tillfälligt** i låtens meny: *I en vecka*, *I fyra veckor* eller, från november till trettonhelgen, *Över julen, till och med 6 januari*. Låten visas med till exempel **Till 6 januari** och kommer tillbaka i spellistan vid första synken efter det datumet. Har du slagit på **Jul** hamnar de låtar du hoppar över julen i spellistan **Topplistor (jul)** i stället. I terminalen lägger du till `--till` med ett datum eller ett antal veckor:

```sh
./topplistor_sv.sh --blockera-lat "last christmas" --till 2027-01-06
./topplistor_sv.sh --blockera-lat "jingle bell rock" --till 4v
```

#### Ändra spellistorna direkt

Med **Ändra spellistorna direkt** påslaget i appen ändras spellistorna så fort du blockerar en artist eller låt, väljer en annan låt, glömmer ett val eller tar bort en blockering. Annars sker det vid nästa synk. Synken bygger då om spellistan utan att söka, utifrån veckans lista, dina val och det sökningen hittade vid förra synken. Det tar två anrop per spellista, och ordningen blir rätt. Låtar som aldrig har sökts, till exempel efter att du slutat blockera en artist vars låtar aldrig söktes, läggs till vid nästa synk. I terminalen gör `--direkt` samma sak tillsammans med `--blockera` och `--blockera-lat`.

För att kunna ändra direkt måste spellistan ha synkats med den här versionen minst en gång, så att synken vet vilken video varje låt fick. Saknas det säger appen till med knappen **Synka nu**. Den synken söker alla låtar en gång, även om listan redan är synkad, och tar med ändringen. Blockeringarna sparas i `blockerade.json`. Nästa synk uppdaterar spellistorna direkt, även om veckans lista redan är synkad.

### Spara inställningar

Lägg till `--spara` så sparas flaggorna i kommandot som standard. Sedan körs synken som vanligt:

```sh
./topplistor_sv.sh --svensktoppen --singlar -r --spara   # spara två listor, i radioordning
./topplistor_sv.sh                                       # använder nu --svensktoppen --singlar -r
```

- **Nya flaggor läggs till:** `--spara` lägger till de flaggor du anger bland de redan sparade, så du kan bygga upp inställningarna stegvis.
- **Stänga av för en körning:** varje flagga har en motsvarighet med `--no-`, till exempel `./topplistor_sv.sh --no-radioordning`. Anger du listor gäller de i stället för de sparade, och `--alla` synkar alla listor.
- **Stänga av permanent:** lägg till `--spara`, till exempel `./topplistor_sv.sh --spara --no-radioordning`.
- **Visa inställningarna:** `./topplistor_sv.sh --visa-installningar`.
- **Ta bort alla:** `./topplistor_sv.sh --rensa-installningar`.

Inställningarna sparas i `installningar.json`. Vid varje körning skrivs det ut vilka sparade inställningar som används.

### Förändringar sedan förra veckan

Varje körning visar vad som har ändrats på listan sedan förra veckan:

```
Förändringar sedan 4 oktober 2026:
    ↑5   2. Lars Winnerbäck - Hälsningar  (var 7)
    ↓2   4. Benjamin Ingrosso - Waste My Time  (var 2)
    ny   9. Molly Hammar - Ängel
  åter  10. Sanna Nielsen - What Love Is
    ut      Laleh - Potatislåten  (var 3)
```

- **↑ och ↓** visar hur många placeringar en låt har klättrat eller fallit.
- **ny** betyder att låten är ny på listan.
- **åter** betyder att låten har varit på listan förut och kommer tillbaka efter att ha varit borta. I appen står det **ÅTER**.
- **ut** betyder att låten har lämnat listan.

Återkomsterna kommer från källan. Svensktoppens topplista på sverigesradio.se märker dem *(Åt)*. Sverigetopplistan märker i stället de nya låtarna *NY*, så en låt som saknades förra veckan och inte är märkt ny kommer tillbaka, till exempel jullåtarna varje december. Går märkningen inte att hämta eller läsa räknas låtarna som nya, och synken försöker hämta den igen vid nästa körning och när appen startar. Låtar som kommer tillbaka räknas inte som nya i notisen eller i **Topplistor (veckans nya)**. Får synken veta om återkomsterna i efterhand uppdateras veckans nya vid nästa automatiska synk.

Låtar som ligger kvar på samma placering visas inte. Jämförelsen gäller placeringarna på listan, så den påverkas inte av `-r` eller av låtar du har hoppat över med `-i`.

Förra veckans lista hämtas från källan, alltså Sveriges Radios föregående avsnitt eller Sverigetopplistans sida för förra veckan. Det görs en gång per ny lista, och resultatet sparas i `tidigare-listor.json`. Förändringarna visas därför redan första gången, och de blir rätt även om du har missat att synka en vecka. Går det inte att hämta jämförs det med den sparade listan. Provkörningar med `--dry-run` visar förändringarna men sparar ingenting.

#### Veckor på listan och högsta placering

I appen visas efter artisten hur länge låten har legat på listan och dess högsta placering, till exempel *Sia · 38 veckor · som bäst 5*. Håll muspekaren över låten för att se när den kom in på listan. Sverigetopplistan har statistiken för varje låt, och den hämtas därifrån. Sveriges Radio har ingen sådan statistik, så för Svensktoppen räknas den fram ur tidigare veckors listor, upp till ett år bakåt. Antalet veckor tas från topplistan på sverigesradio.se. För en låt som kommer tillbaka letar synken bakåt förbi veckorna då den var borta, så att högsta placeringen och veckan då den kom in blir rätt. Hittas inte alla veckor visas inte när den kom in.

Första synken hämtar statistiken för alla låtar. Den tar några sekunder för Sverigetopplistan och lite längre för Svensktoppen. Sedan räknas den upp vecka för vecka, så bara nya låtar behöver hämtas. Statistiken sparas i `tidigare-listor.json`.

### Svensktoppen och bubblarna

I Svensktoppen spelas också veckans tre bubblare, och ibland återblickar, som inte är med på listan. Sveriges Radios API har bara låtlistan för sändningen, som inte skiljer på dem. Därför läser synken också [Svensktoppens topplista](https://www.sverigesradio.se/topplista.aspx?programid=2023) på sverigesradio.se, som har listans tio låtar med riktiga placeringar och bubblarna för sig. Spellistan får listans låtar i listans ordning, och synken säger vilka låtar den hoppar över. Topplistan skriver ibland artisterna annorlunda än API:et, till exempel "A & B" i stället för "B, A". Låtarna paras därför ihop, och namnen från API:et behålls, så att dina val och tidigare veckor fortsätter att gälla. Antalet veckor på listan tas också från topplistan.

Går topplistan inte att använda slutar synken inte fungera. I stället tas alla låtar som spelades med, i den ordning de spelades, och du får en varning:

- **Sidan går inte att läsa**, till exempel för att Sveriges Radio har gjort om den. Varningen kommer varje gång tills läsningen i `sr_toplist` är rättad.
- **Sidan går inte att nå eller har inte veckans lista än.** En schemalagd synk väntar då och försöker igen vid nästa körning, i upp till två dagar efter sändningen. En synk du startar själv tar med alla låtar direkt. Synka Svensktoppen med tvingad uppdatering när topplistan är uppdaterad.

Efter en schemalagd synk kommer varningen som skrivbordsnotis, i appen visas den på listans sida och i terminalen som en rad som börjar med "Varning:".

### Matchning

Varje låt får ett matchningsvärde som visar hur väl titel och artist från listan stämmer med det som hittades på YouTube Music:

```
 19.   95%  Miley Cyrus - Bass Persuades (Radio Edit)
            -> Miley Cyrus - Bass Persuades
 22. ! 77%  Pinkpantheress, Zara Larsson - Stateside
            -> PinkPantheress - Stateside
```

- **100 %**: titel och artister stämmer exakt (skiftläge och skiljetecken räknas inte).
- **95 %**: titeln stämmer bara om man bortser från tillägg som *(Radio Edit)* eller *(Remix)*.
- **Under 90 %**: markeras med `!`. Ofta är det fel version, till exempel originalet i stället för en version med en gästartist, men det kan också vara fel låt.

Skriptet söker både med och utan din inloggning och jämför de 20 första träffarna från varje sökning. Ingen av sökningarna är pålitlig ensam: inloggad saknas ibland originalet helt, och utan inloggning saknas andra låtar. Den träff som matchar bäst väljs. Gästartister i titeln, som *(feat. Zara Larsson)* eller *+ Zara Larsson*, räknas som artister. Artisterna jämförs också tillsammans utan bindeord, så *Prince And The Revolution* matchar *Prince & The Revolution* och *Florence And The Machine* matchar *Florence + The Machine*.

### Välja själv

Med `-i` (eller `--valj`) får du välja själv för varje låt som inte matchar till 100 %. Du får upp till 20 träffar, bäst först:

```sh
./topplistor_sv.sh -i
```

```
 19.   95%  Miley Cyrus - Bass Persuades (Radio Edit)
            1.  95%  Miley Cyrus - Bass Persuades
            2.  76%  Miley Cyrus - Bass Persuades Remixx
            3.  33%  Miley Cyrus - Maybe You're Right
            Välj [Enter = 1, s = hoppa över, annat = sök på nytt eller klistra in en länk]:
```

- **Enter** tar förslaget.
- **En siffra** väljer en annan träff.
- **`s`** hoppar över låten, så att den inte kommer med i spellistan.
- **Annan text** gör en ny sökning, till exempel om rätt version inte finns bland träffarna.
- **En länk** till låten väljer just den, om sökningen inte hittar rätt. Använd *Dela* → *Kopiera länk* på YouTube Music, till exempel `https://music.youtube.com/watch?v=eQEmTzYaiG0&si=…`. Länkar från youtube.com och youtu.be fungerar också.

Dina val sparas i `val.json` och används automatiskt nästa gång samma låt finns på listan, så du behöver bara välja en gång per låt. Sådana låtar visas med `val` i stället för ett matchningsvärde:

```
 19.   val  Miley Cyrus - Bass Persuades (Radio Edit)
            -> Miley Cyrus - Bass Persuades Remixx
 26.   val  Taylor Swift - I Knew It, I Knew You  (hoppas över)
```

#### Rätta en felaktig träff

Även en låt som matchar till 100 % kan bli fel, till exempel *Robyn Adele Anderson - Dancing On My Own* i stället för Robyns original. I appen väljer du **Välj annan låt…** i låtens meny (⋮). Då får du upp till 20 träffar att välja bland, utan att synka. Är du osäker på vilken version som är rätt trycker du på ▶ vid träffen. Då öppnas just den versionen på YouTube Music i din webbläsare och börjar spela, med ditt konto om du är inloggad där. Samma knapp finns i valrutan under en synk med *Välj själv*. Hittar sökningen inte rätt låt alls klistrar du in en länk till den i sökfältet och trycker Enter. Använd *Dela* → *Kopiera länk* på YouTube Music. I terminalen gör du så här:

```sh
./topplistor_sv.sh --valj-om "dancing on my own"
```

Du får då välja för alla låtar vars "artist - titel" innehåller texten, även om de har ett sparat val. Valet sparas som vanligt, och spellistan uppdateras direkt vid synken.

Hittas inga träffar alls sparas inget när du hoppar över, utan låten söks på nytt nästa gång. Annars skulle en tillfällig miss i sökningen bli permanent.

I appen ser du alla sparade val under **Visa sparade val…** i menyn. Där kan du söka, lyssna på den valda versionen (▶), ta bort enstaka val eller rensa alla. Ångra finns i notisen efteråt, om du har klickat fel. I terminalen visar du dem med `./topplistor_sv.sh --visa-val`.

Vill du ändra dig om en enskild låt glömmer du valet för den. I appen gör du det från låtens meny (⋮) eller under *Visa sparade val…*:

```sh
./topplistor_sv.sh --glom-val-for "billie jean"
```

Texten jämförs med "artist - titel", så `--glom-val-for "humlan"` glömmer alla val för Humlan Djojj. Vill du börja om helt tar du bort alla sparade val med `--glom-val` och kör sedan med `-i` igen:

```sh
./topplistor_sv.sh --glom-val -i
```

Nästa synk uppdaterar spellistorna direkt när du har glömt ett val, även om veckans lista redan är synkad.

Flaggan går att kombinera med `--dry-run` om du vill prova utan att ändra spellistan. Valen sparas inte vid en provkörning.

## Så fungerar det

1. Hämtar veckans listor. Svensktoppen kommer från låtlistan för senaste avsnittet i [Sveriges Radios öppna API](https://api.sr.se/api/documentation/v2/). Sverigetopplistan har inget API, så skriptet läser listans webbsida på sverigetopplistan.se. Finns inte veckans lista än tas förra veckans.
2. Startar Chromium med en egen profil (`browser-profile/`) och läser ut inloggningscookies för YouTube Music. Om du inte är inloggad visas fönstret så att du kan logga in.
3. Söker upp varje låt på YouTube Music med [ytmusicapi](https://github.com/sigma67/ytmusicapi) och väljer den träff som matchar bäst (se [Matchning](#matchning)). Sökningen görs både med och utan inloggning (se [Matchning](#matchning)). En provkörning loggar inte in, men använder inloggningen om du redan är inloggad.
4. Skapar spellistan (privat) om den inte finns och fyller den med veckans låtar.

## Filer

| Fil | Beskrivning |
| --- | --- |
| `topplistor_sv.sh` | Det enda du behöver köra i terminalen. Installerar beroenden vid behov och startar synken. |
| `topplistor_sv.py` | Själva synken. |
| `topplistor_sv_gui.sh`, `topplistor_sv_gui.py` | Appen. |
| `topplistor_sv_setup.py` | Fönstret som visar förloppet när appen installerar det som behövs första gången, eller uppdaterar sina paket. |
| `topplistor_sv.svg` | Appens ikon. |
| `requirements.txt` | Python-paket som behövs. |
| `browser-profile/` | Skapas vid första körningen och innehåller din inloggning. **Dela den aldrig.** Den finns i `.gitignore`. |
| `val.json` | Dina sparade val från `-i`. Den finns i `.gitignore`. |
| `blockerade.json` | Dina blockerade artister. Den finns i `.gitignore`. |
| `installningar.json` | Dina sparade inställningar från `--spara`. Den finns i `.gitignore`. |
| `tidigare-listor.json` | Senaste och föregående veckans listor, för att visa förändringar. Den finns i `.gitignore`. |

## Felsökning

- **Google säger att webbläsaren kanske inte är säker:** Google nekar ibland inloggning i webbläsare som styrs av ett skript. Prova igen senare.
- **Logga in på ett annat konto:** tryck **Logga ut** i appens sidopanel och sedan **Logga in**, eller kör `./topplistor_sv.sh --logga-ut` och synka.
- **Spellistan uppdateras inte fast du har ändrat den för hand:** skriptet hoppar över listor som redan är synkade. Kör med `-f` så uppdateras spellistan ändå.
- **"Kunde inte läsa listan från Sverigetopplistan, sidan har kanske ändrats":** skriptet läser sverigetopplistan.se:s webbsida, och har sidan fått ett nytt utseende behöver läsningen i `fetch_stl_chart` uppdateras. Svensktoppen påverkas inte.
- **Något är trasigt med installationen:** ta bort mappen `.venv/` så installeras allt på nytt vid nästa körning.

## Licens

[GPL-3.0](LICENSE)

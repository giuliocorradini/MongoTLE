# 5 Sperimentazione e risultati

Verifichiamo quindi se il sistema che abbiamo progettato risponde alla domanda di ricerca.

> Conviene tenere le posizioni dei satelliti precalcolate in MongoDB, invece di calcolarle a ogni richiesta? In particolare: la risposta nel campo di ripresa resta rapida quando lo storico si allunga, e in quali richieste il precalcolo è più veloce del calcolo su richiesta?

Tutte le prove si svolgono su un Apple M2 con 8 core (4 ad alte prestazioni e 4 a basso consumo) e 16 GB di memoria. MongoDB 7.0.37 gira su un singolo nodo in un container Docker, dentro una macchina virtuale Linux con 8 core e 11.7 GB, e la cache di WiredTiger è fissata a 2 GB. Il client è un programma Python, sulla stessa macchina, che invia una richiesta alla volta.

## 5.1 Dati, volumi e richieste

Il catalogo è l’istantanea del 10 luglio 2026, con 15985 oggetti, e tutte le posizioni partono dallo stesso istante. Per far crescere il numero di documenti allunghiamo il tempo su cui propaghiamo le orbite, mentre ogni segmento rappresenta sempre 30 secondi di moto. Le prove sono state fatte su cinque volumi:

| Segmenti per oggetto | 63       | 313   | 541   | 1081 | 2162 |
|----------------------|----------|-------|-------|------|------|
| Storico              | 31.5 min | 2.6 h | 4.5 h | 9 h  | 18 h |
| Documenti (milioni)  | 1.0      | 5.0   | 8.6   | 17.3 | 34.6 |

A ogni volume ripetiamo le stesse 30 richieste nel campo di ripresa (un campo di 30′ × 40′ ripreso da Modena, con 10 minuti di posa). Gli istanti delle richieste cadono nei primi 15 minuti dello storico, quindi a ogni volume il database deve restituire gli stessi satelliti, e cambia solo la quantità di documenti in cui cercarli. Per il cielo intero interroghiamo invece 30 istanti, con un’elevazione minima di 15°, e misuriamo sia la prima pagina di risultati sia l’attraversamento di tutte le pagine.

Per ogni volume e indice eseguiamo tre richieste di riscaldamento e poi le 30 richieste, una alla volta. La latenza va dalla pianificazione sul client alla fine del raffinamento, quindi comprende anche il secondo stadio, e ne riportiamo mediana e 95° percentile. Le chiavi esaminate e i documenti letti vengono da `explain`, lo spazio occupato da `$collStats`. Prima delle misure abbiamo verificato che la query trovi tutti i transiti, e solo quelli, confrontandola con un calcolo indipendente: la verifica è descritta nella sezione [A.5](appendice.md#a5-correttezza).

## 5.2 Risultati

Per ogni volume di dati proviamo cinque configurazioni di indice (tabella [10](appendice.md)), una alla volta, ciascuna come unico indice secondario costruito dopo il caricamento: `id`, senza indici applicativi; `time` e `space`, con il solo tempo o la sola posizione; `prod` e `timefirst`, composti, con la cella prima o dopo il tempo.

**Tabella 5.** Latenza p50 / p95 per configurazione e volume, con il filtro sul tempo in ogni ramo dell’`$or`.

| Indice | 1.0M (0.5 h) | 5.0M (2.6 h) | 8.6M (4.5 h) | 17.3M (9 h) | 34.6M (18 h) |
|----|----|----|----|----|----|
| `id` | 1.48 / 1.58 s | 6.56 / 6.90 s | 11.6 / 12.1 s | 25.4 / 26.2 s | 51.0 / 52.5 s |
| `time` | 2.29 / 2.34 s | 2.27 / 2.33 s | 2.26 / 2.34 s | 2.27 / 2.32 s | 2.27 / 2.34 s |
| `space` | 103 / 134 ms | 298 / 424 ms | 0.66 / 1.45 s | 3.29 / 5.75 s | 12.7 / 21.3 s |
| `prod` | 64 / 96 ms | 70 / 99 ms | 79 / 116 ms | 92 / 138 ms | 127 / 228 ms |
| `timefirst` | 61 / 90 ms | 66 / 88 ms | 64 / 102 ms | 69 / 106 ms | 68 / 115 ms |

Senza un indice applicativo, `id` legge tutta la collection a ogni richiesta, e il tempo cresce in proporzione ai documenti. A 18 ore di storico impiega 51 secondi al p50. L’indice `time` legge sempre lo stesso numero di chiavi e il suo tempo resta fermo a 2.27 secondi a prescindere dal volume di documenti. È però lento, perché per ogni chiave deve leggere il documento e controllare la posizione, anche per satelliti lontani dal campo. L’indice `space`, al contrario, non conosce il tempo, e trova i segmenti nelle calotte in tutto lo storico. Oltre le 4.5 ore rallenta più che in proporzione, perché indice e documenti non stanno più nella cache.

I due indici composti uniscono i due filtri e sono i soli che restano sotto i 250 ms a ogni volume. Con `prod` la latenza cresce lentamente con lo storico, mentre con `timefirst` resta tra 61 e 69 ms da 1 a 34.6 milioni di documenti. Di questi, il database ne impiega 12–14, e il resto è il raffinamento sul client. Possiamo quindi rispondere alla prima parte della domanda di ricerca: con `timefirst` la risposta nel campo di ripresa resta rapida e non dipende dallo storico, almeno nell’intervallo misurato.

## 5.3 Il tempo dentro o fuori dai rami, e l’ordine dei campi

Nella query della sezione [3.5](03-modellazione.md#35-query) la condizione sul tempo compare in ogni ramo dell’`$or`, ma potremmo anche scriverla una sola volta fuori dall’`$or`. La mia ipotesi era che le due forme si equivalessero, perché tutti i satelliti sono propagati sulla stessa griglia di istanti a passi di 30 secondi. Per verificarlo confrontiamo con `explain` le chiavi esaminate e i documenti letti, e controlliamo che le due forme restituiscano gli stessi candidati.

**Tabella 6.** Le quattro combinazioni a 2162 segmenti per oggetto (34.6 milioni di documenti), medie sulle 30 richieste. Le richieste restituiscono in media 489 segmenti.

| Indice      | Tempo          | Chiavi esaminate | Documenti letti | Latenza p50 |
|-------------|----------------|------------------|-----------------|-------------|
| `prod`      | fuori dai rami | 69959            | 118640          | 862 ms      |
| `prod`      | nei rami       | 69946            | 696             | 127 ms      |
| `timefirst` | fuori dai rami | 213443           | 118640          | 1171 ms     |
| `timefirst` | nei rami       | 2085             | 696             | 68 ms       |

L’ipotesi non regge. Con il tempo fuori dai rami, MongoDB pianifica ogni ramo conoscendo solo la fascia e il cono, e nessuna scansione limita `seg_start`. Il piano legge quindi tutti i segmenti che cadono nelle calotte, in ogni istante dello storico, e li rilegge in un secondo `FETCH`, sopra l’`$or`, per scartare quelli fuori dalla posa: per questo, con `prod`, i documenti letti superano le chiavi esaminate. I documenti letti crescono con lo storico, da 3472 a 63 segmenti per oggetto fino a 118640 a 2162. Con il tempo nei rami, invece, restano 696 a ogni volume, circa 1.4 volte i segmenti restituiti. Le due forme hanno restituito gli stessi candidati in tutte le richieste, quindi ripetere il tempo nei rami non cambia la risposta.

L’altra differenza riguarda l’ordine dei campi. Ho inizialmente costruito `prod` seguendo la regola ESR di MongoDB \[[4, «The ESR (Equality, Sort, Range) Guideline»](bibliografia.md)\], che consiglia di mettere prima i campi cercati per uguaglianza (*equality*), poi quelli usati per ordinare (*sort*) e infine quelli cercati per intervallo (*range*). La fascia è un’uguaglianza e la posa sembrava un intervallo, quindi ho messo il tempo in fondo, dopo la cella. Eppure, con il tempo nei rami, `timefirst` esamina 2085 chiavi e `prod` quasi 70000.

La posa sembra un intervallo, ma i segmenti sono allineati ai 30 secondi, quindi una posa di 10 minuti contiene esattamente 21 istanti. Per l’indice la condizione sul tempo equivale a 21 uguaglianze, il cui numero dipende dalla posa e non dallo storico. Con `timefirst`, per ognuno dei 21 istanti l’indice salta direttamente agli intervalli di celle del cono. Con `prod`, invece, le celle di un punto sono così fini che quasi ogni chiave ha una cella diversa, e dentro un intervallo di celle compaiono tutti gli istanti dello storico. L’indice deve quindi esaminare ogni chiave e scartare quelle fuori dalla posa, e le chiavi esaminate crescono con lo storico. Con `timefirst` restano invece 2085 a ogni volume, e l’indice è anche più piccolo (653 contro 916 MiB di `prod`).

## 5.4 Il cielo intero

Il vantaggio di `timefirst` è ancora più netto sul cielo intero. A 18 ore di storico, misurati nella stessa sessione, la prima pagina arriva in 54 ms contro 1368 ms con `prod`, e l’attraversamento completo in 325 ms contro 9.6 secondi. La query del cielo intero chiede i segmenti di un solo istante, quindi il tempo è una vera uguaglianza, e `$geoNear` ordina i risultati per distanza. Con `timefirst` la chiave segue esattamente l’ordine raccomandato dalla regola ESR: uguaglianza sulla fascia, uguaglianza sul tempo e, per ultimo, il campo su cui si ordina. La paginazione ad anelli richiede però più andate e ritorno tra client e server; una sola query con `$geoWithin` le eviterebbe, ma dovrebbe comunque restituire tutti i satelliti visibili.

## 5.5 Dove stanno le pagine: cache e memoria

Finora tutte le latenze sono misurate a cache calda. Una pagina dell’indice o della collection, però, può trovarsi in tre livelli, ciascuno più lento del precedente: la cache di WiredTiger, nella memoria di `mongod`, con le pagine decompresse; la page cache del kernel della macchina virtuale, con le pagine compresse; il disco virtuale, che è un file sul Mac. Il Mac può però tenere in memoria anche questo file, quindi a freddo le letture possono essere più veloci che su un disco reale.

Per misurare quanto pesano i livelli svuotiamo le cache prima della prima richiesta. A cache calda la prima richiesta impiega 65–68 ms, con la sola cache di WiredTiger vuota 120 ms, e con anche la page cache vuota 145–162 ms, sia a 5 sia a 34.6 milioni di documenti. Le pagine da recuperare dai livelli lenti sono poche, perché ogni richiesta legge circa 700 documenti a prescindere dallo storico.

Nella sezione [4.2](04-ingestione.md#42-indice-prima-o-dopo-il-caricamento) abbiamo visto che un indice creato prima del caricamento occupa più spazio, perché le sue pagine restano piene circa a metà. Per capire se quelle pagine si pagano quando la memoria scarseggia, confrontiamo l’indice `timefirst` compatto con lo stesso indice creato prima del caricamento, che chiamiamo gonfiato, su 34.6 milioni di documenti. Riduciamo la cache di WiredTiger fino a 256 MiB, così che l’indice non ci stia per intero, e in una seconda serie di prove svuotiamo anche la page cache. Alle richieste fisse e al cielo intero aggiungiamo 30 richieste distribuite su tutte le 18 ore di storico, che toccano parti diverse dell’indice.

**Tabella 7.** Latenza in ms con l’indice `timefirst` compatto / gonfiato, 34.6 milioni di documenti, per stato della page cache e dimensione della cache di WiredTiger. Ogni valore è la p50 delle 30 richieste di una passata, mediana di tre passate: a regime con la page cache calda, dopo lo svuotamento con quella fredda. Pagine: pagine dell’indice lette a freddo con 2 GB.

| Richieste | Calda, 2 GB | Calda, 512 MiB | Calda, 256 MiB | Fredda, 2 GB | Fredda, 256 MiB | Pagine |
|----|----|----|----|----|----|----|
| fisse | 66 / 69 | 67 / 67 | 67 / 70 | 75 / 84 | 75 / 84 | 552 / 785 |
| distribuite | 77 / 72 | 86 / 86 | 92 / 85 | 160 / 191 | 139 / 194 | 8442 / 10439 |
| cielo intero | 327 / 334 | 331 / 332 | 330 / 337 | 326 / 336 | 324 / 332 | 549 / 728 |

Con la page cache calda la latenza non cambia in modo misurabile, anche se l’indice gonfiato può leggere più pagine, fino a 3 volte: le pagine mancanti arrivano in fretta dalla page cache. Con la page cache fredda, invece, l’indice gonfiato è sempre più lento, di 9 ms sulle richieste fisse e fino a 55 ms su quelle distribuite. Il ritardo segue probabilmente il numero di pagine lette e non i byte, che con l’indice compatto sono anzi di più. Costruire l’indice dopo il caricamento conviene quindi anche in lettura, quando le pagine vanno lette dal disco.

## 5.6 Vista precalcolata o calcolo su richiesta

L’intero progetto si basa sull’idea che precalcolare le posizioni e indicizzarle convenga rispetto a calcolarle a ogni richiesta. Per verificarlo ho misurato il tempo impiegato dalla propagazione dei TLE su richiesta, l’approccio di strumenti come Astrosat \[[8](bibliografia.md)\], sugli stessi satelliti e istanti del database e con lo stesso raffinamento.

**Tabella 8.** Latenza p50 / p95, database con `timefirst` a 313 segmenti per oggetto.

| Richiesta                              | Calcolo su richiesta | Database     |
|----------------------------------------|----------------------|--------------|
| Campo di ripresa, posa di 10 minuti    | 198 / 235 ms         | 68 / 106 ms  |
| Campo di ripresa, posa di 30 minuti    | 656 / 730 ms         | 302 / 381 ms |
| Cielo intero, attraversamento completo | 6–15 ms              | 342 / 449 ms |

Per la seconda parte della domanda di ricerca, nel campo di ripresa il database è circa tre volte più veloce del calcolo su richiesta con una posa di 10 minuti, e 2.2 volte con una posa di 30 minuti. La sua latenza non cresce con lo storico, almeno fino a 18 ore, quindi il calcolo su richiesta non lo sorpassa. Sul cielo intero, invece, il calcolo su richiesta resta molto più veloce, mentre il database impiega un tempo da 23 a 57 volte superiore. Il precalcolo ha un costo: un’ora di storico richiede circa 20 secondi tra generazione, caricamento e costruzione dell’indice, ma su campi piccoli si risparmia circa 130 ms per richiesta.

Con più utenti il conto dovrebbe diventare più favorevole al database. La propagazione si paga una volta sola e serve tutte le richieste, mentre il calcolo su richiesta costa circa 0.2 secondi di CPU per ogni richiesta. Va riconosciuto che anche un servizio senza database potrebbe calcolare le posizioni una volta e tenerle in memoria per tutti gli utenti. Il database aggiunge però persistenza, indici e la possibilità di distribuire i dati.

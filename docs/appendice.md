# Appendice A. Approfondimenti

## A.1 Dalla query al piano di esecuzione

Una query parte da un’operazione che contiene un filtro sui documenti: `find`, `count`, `distinct`, `update`, `delete` e `aggregate` \[[4, «explain»](bibliografia.md)\]. Le query del progetto sono pipeline di aggregazione. Il filtro viene trasformato in un piano di esecuzione: un albero di stadi, in cui ogni stadio riceve documenti o chiavi dai figli e li passa al genitore.

Le foglie dell’albero sono gli stadi da cui parte il flusso dei dati: scorrono un B-tree e producono documenti o `RecordId` per i nodi superiori. Sono di due tipi:

- `COLLSCAN` legge l’intera collection nell’ordine dei `RecordId`, documento per documento, e scarta quelli che non soddisfano il filtro. Non usa nessun indice, nemmeno quello su `_id`;

- `IXSCAN` scorre uno o più intervalli di chiavi nel B-tree di un indice e restituisce i `RecordId` corrispondenti.

I nodi interni elaborano ciò che ricevono dai figli. Il più importante è `FETCH`, che torna a leggere la collection: per ogni `RecordId` ricevuto cerca il documento nel B-tree della collection, con un accesso puntuale invece di una scansione, e applica la parte del filtro che l’indice non ha potuto verificare. Altri nodi uniscono i risultati di più rami (`OR`), li ordinano (`SORT`) o tengono solo i campi richiesti (`PROJECTION`). La radice restituisce il risultato al chiamante \[[4, «Explain Results»](bibliografia.md)\].

Per costruire il piano il query planner cerca, per ogni condizione del filtro, gli indici che possono soddisfarla e combina le scelte in uno o più piani candidati. Se nessun indice è utilizzabile resta solo il `COLLSCAN`. Quando i candidati sono più di uno, il planner li mette alla prova per un breve periodo e tiene il più efficiente \[[4, «Query Plans»](bibliografia.md)\]. Con un `$or` il planner pianifica separatamente ogni ramo, che può così usare un proprio indice e propri intervalli di chiavi \[[4, «\$or»](bibliografia.md)\].

## A.2 Leggere un piano con explain

Il comando `explain` restituisce il piano scelto per una query. In modalità `executionStats` mostra il piano vincente, esegue la query e conta, per ogni stadio e in totale, le chiavi esaminate, i documenti esaminati e i documenti restituiti \[[4, «Explain Results»](bibliografia.md)\]. Il confronto tra questi numeri misura l’efficienza di un piano: idealmente leggiamo poco più di quanto restituiamo. Sono le grandezze che useremo per confrontare gli indici nella sezione [5](05-sperimentazione.md#5-sperimentazione-e-risultati).

Se tutti i campi del filtro e del risultato sono contenuti in un solo indice, il `FETCH` non serve: la query si risponde leggendo solo l’indice, e `explain` riporta zero documenti esaminati. Si parla allora di query coperta \[[4, «Query Optimization»](bibliografia.md)\]. Una query geospaziale, invece, deve comunque leggere i documenti, perché le celle S2 approssimano la regione per eccesso e la geometria va verificata sul documento. La tabella 9 mostra i tre casi su una collection di circa cinque milioni di documenti.

**Tabella 9.** Piani di esecuzione su 5003305 documenti (cache calda, latenza mediana).

| Query | Indice | Piano | Chiavi esaminate | Documenti esaminati | Latenza |
|----|----|----|----|----|----|
| Traccia di un satellite (1 h) | nessuno | `SORT ← COLLSCAN` | 0 | 5003305 | 1232 ms |
| Traccia di un satellite (1 h) | `{norad_id, seg_start}` | `FETCH ← IXSCAN` | 120 | 120 | 2 ms |
| Conteggio per fascia (1 h) | nessuno | `PROJECTION ← COLLSCAN` | 0 | 5003305 | 2401 ms |
| Conteggio per fascia (1 h) | `{seg_start}` | `PROJECTION ← FETCH ← IXSCAN` | 1918200 | 1918200 | 3671 ms |
| Conteggio per fascia (1 h) | `{seg_start, tier}` | `PROJECTION_COVERED ← IXSCAN` | 1918200 | 0 | 1179 ms |

La traccia di un satellite mostra il caso ideale: l’indice riduce cinque milioni di letture a 120. Il conteggio per fascia insegna invece che un indice non è sempre un vantaggio. La query deve leggere il 38% della collection, e 1.9 milioni di `FETCH`, ognuno un accesso puntuale alla collection, costano più di una lettura sequenziale completa. Solo l’indice coprente, che evita del tutto i `FETCH`, batte la scansione.

## A.3 Come scegliere i confini delle fasce: dettagli

Questa parte completa la sezione [3.6](03-modellazione.md#36-come-scegliere-i-confini-delle-fasce).

L’escursione del tetto è calcolata per un satellite visto a 20° sopra l’orizzonte, un’elevazione bassa per un’osservazione. Più in alto la parallasse è minore, e con essa l’escursione. Il valore di 5° è un compromesso sul numero di fasce: con un tetto di 3° le fasce sarebbero 19, con uno di 20° sarebbero 7.

Una fascia inizia sempre da un satellite, mai in una zona vuota, e il suo confine superiore deve coincidere con quello inferiore della successiva, altrimenti un satellite che cambia quota potrebbe restare senza fascia. Il confine cade quindi sul primo satellite della fascia successiva. Il tetto di 5° vale tra i satelliti di una fascia, ma nella coda, dove i satelliti sono radi, il confine può trovarsi molto più in alto dell’ultimo satellite, e da confine a confine l’escursione può arrivare al doppio del tetto. Il cono di ricerca si calcola sui confini, perché deve trovare anche un satellite che nel frattempo sia salito o sceso nel vuoto. Sono però fasce con pochi satelliti, quindi un cono più largo costa poco.

I confini, infine, sono stati calcolati su un catalogo di qualche giorno precedente a quello usato nelle prove, e poi fissati nel codice. Nel frattempo alcuni satelliti hanno cambiato leggermente quota, e quelli vicini a un confine sono passati nella fascia accanto. Le fasce restano valide, ma il numero di satelliti e l’escursione di alcune si discostano un poco dai valori di progetto.

![Figura 5](images/altitude_tiers.png)

**Figura 5.** Distribuzione delle quote dei 15985 satelliti del catalogo (scala logaritmica) e le 12 fasce, con il numero di satelliti in ciascuna. Nella zona densa le fasce non sono esattamente uguali (da 1830 a 3797 satelliti) perché i confini sono stati calcolati su una versione precedente del catalogo.

## A.4 Indice prima o dopo il caricamento: dettagli

Questa parte completa la sezione [4.2](04-ingestione.md#42-indice-prima-o-dopo-il-caricamento).

Le pagine divise le contiamo con le statistiche che WiredTiger tiene per ogni indice, lette con `$collStats`: sono le pagine scritte come più blocchi, cioè divise.

Per una seconda verifica mi serviva un caso in cui cambiasse solo l’ordine di arrivo delle chiavi, a parità di documenti e di indice. L’indice `_id` me lo offre, perché posso scegliere tra due tipi di chiave: l’`ObjectId`, che arriva quasi in ordine, e l’intero deterministico, che raggruppa le chiavi per satellite. Ho misurato due situazioni, con solo l’indice `_id` e documenti identici a parte il tipo di `_id`.

- *Caricamento da zero*, 5 milioni di documenti. Con l’intero le chiavi crescono satellite dopo satellite, quindi arrivano anch’esse quasi in ordine. I due indici sono quasi uguali (141.6 contro 136.8 MiB) e così i tempi (da 43.7 a 45.0 s contro 45.7 s con un solo processo).

- *Estensione dello storico*, 2.5 milioni di documenti aggiunti a 2.5 milioni. Con l’intero, i segmenti nuovi di ogni satellite vanno inseriti tra il suo ultimo segmento e il primo del satellite successivo, cioè in mezzo all’indice, mentre con l’`ObjectId` vanno ancora in fondo. Le pagine divise sono 4609 contro 71, e l’indice con l’intero è più grande del 60% (220 contro 137 MiB). Il tempo di inserimento non cambia (21.6 contro 21.7 s), perché entrambi gli indici stanno per intero nella cache di WiredTiger.

A parità di chiavi, quindi, un indice che riceve chiavi in mezzo occupa più spazio di uno che le riceve in ordine, e la differenza viene dalle pagine divise. La scelta dell’`_id` pesa solo sul suo indice, perché la collection è ordinata per `RecordId` e non per `_id`.

## A.5 Correttezza

Per assicurarci che la query trovi tutti e soli i transiti corretti, ho scritto un riferimento indipendente (modulo `mongotle/validation/reference.py`), che non usa né MongoDB né il codice della query ma calcola i transiti propagando manualmente le orbite dai TLE.

La query ha due stadi, e ciascuno può sbagliare in modo diverso. Il primo, in MongoDB, può restituire candidati in più, ma non deve perdere nessun satellite che attraversa il campo, perché il secondo stadio non potrebbe più recuperarlo. Il raffinamento, invece, deve tenere tutti i transiti veri, scartare gli altri e calcolare gli istanti di ingresso e di uscita. Per ogni richiesta confrontiamo quindi il risultato con il riferimento e contiamo tre errori: i transiti persi dal primo stadio, quelli persi dal raffinamento e i falsi positivi.

Il carico di verifica (modulo `mongotle/validation/correctness.py`) comprende 212 richieste da quattro osservatori: Modena, un sito equatoriale a 2800 m di quota, uno a 60° nord e uno a 35° sud. Latitudini e quote diverse cambiano la porzione di cielo visibile e la geometria della parallasse. Le richieste sono costruite per mettere alla prova i punti deboli di ciascuno stadio.

- *Transiti in ogni gruppo di fasce, a metà posa e in istanti che non coincidono con l’inizio di un segmento:* verificano i coni di tutte le fasce e l’interpolazione tra i due estremi di un segmento.

- *Satelliti che passano 2′ dentro e 2′ fuori dal bordo del campo:* verificano la precisione del raffinamento proprio dove un errore di geometria trasformerebbe un transito in un falso negativo, o viceversa.

- *Campi a bassa elevazione, con distanza zenitale tra 70° e 80°:* qui la parallasse è massima, e i coni delle fasce sono più difficili da dimensionare.

- *Transiti appena dentro e appena fuori dalla posa:* verificano i margini della condizione sul tempo, compreso il segmento già in corso quando la posa comincia.

- *Pose da 30 minuti e puntamenti casuali:* controllano che la query funzioni anche con finestre più lunghe e in casi qualsiasi, non solo in quelli costruiti apposta.

Il raffinamento interpola la traiettoria a passi di un secondo, ma non controlla solo i punti: unisce due posizioni consecutive con un segmento e lo interseca con il rettangolo del campo. Un satellite veloce che attraversa il campo tra due campioni viene quindi trovato lo stesso. Il riferimento usa lo stesso principio, con un’implementazione separata.

La verifica è stata fatta su una collection di un milione di documenti (63 segmenti per oggetto). Le 212 richieste contengono 750 transiti nel riferimento, più altri 72 al limite del campo o della posa. La query li ha trovati tutti, senza falsi positivi, e gli istanti di ingresso e di uscita differiscono da quelli del riferimento di 0.09 ms in mediana e di 9.3 ms al massimo. Nelle misure della sezione [5](05-sperimentazione.md#5-sperimentazione-e-risultati), inoltre, controlliamo che ogni configurazione di indice restituisca per le 30 richieste gli stessi satelliti.

## A.6 Configurazioni di indice

**Tabella 10.** Le cinque configurazioni di indice confrontate nella sezione [5.2](05-sperimentazione.md#52-risultati).

| Nome indice | Chiave | Cosa isola |
|----|----|----|
| `id` | solo `_id` | nessun indice applicativo: la query legge tutta la collection |
| `time` | `{seg_start: 1}` | solo il filtro sul tempo |
| `space` | `{location: "2dsphere"}` | solo il filtro sulla posizione |
| `prod` | `{tier: 1, location: "2dsphere", seg_start: 1}` | composto, con la cella prima del tempo |
| `timefirst` | `{tier: 1, seg_start: 1, location: "2dsphere"}` | composto, con il tempo prima della cella |

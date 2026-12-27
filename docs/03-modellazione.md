# 3 Modellazione: dalla parallasse al documento

## 3.1 La parallasse

Nella sezione [1](01-introduzione.md#1-introduzione) abbiamo rappresentato il cielo come una sfera e i suoi oggetti come punti su di essa. Per le stelle funziona: sono così lontane che le vediamo nella stessa direzione da qualunque punto della Terra. Un satellite invece orbita a poche centinaia di chilometri da noi, e per effetto della parallasse due osservatori in luoghi diversi lo vedranno in punti diversi del cielo rispetto alle stelle (figura 2).

Ci interessa sapere che l’angolo di parallasse p, cioè la differenza tra la direzione in cui vediamo il satellite e quella in cui lo vedremmo dal centro della Terra, dipende da due grandezze: la quota h del satellite e la distanza angolare dallo zenit z a cui lo osserviamo. La quota è una proprietà del satellite, mentre la distanza zenitale dipende da dove si trova l’osservatore.

Poiché la direzione vista dall’osservatore cambia con chi osserva, non possiamo precalcolarla e indicizzarla per ogni possibile osservatore. Ho quindi salvato nel database la direzione vista dal centro della Terra, che per ogni satellite e ogni istante è unica, espressa in AR e DEC come quella delle stelle.

![Figura 2](images/parallax_geometry.png)

**Figura 2.** Geometria della parallasse (schema non in scala, quota molto esagerata). Dal centro della Terra O e dall’osservatore A una stella si vede nella stessa direzione, mentre il satellite S si vede in due direzioni che differiscono dell’angolo p. L’angolo cresce con la distanza zenitale z e diminuisce con la quota h.

## 3.2 Che cosa rappresenta un documento

Ogni documento rappresenta un satellite in un intervallo di 30 secondi, da `seg_start` a `seg_end`, che chiamiamo segmento. Il campo `location` contiene la direzione geocentrica media del satellite nel segmento.

**Tabella 1.** Campi principali di un documento.

| Campo | Contenuto |
|----|----|
| `norad_id`, `name` | identificativo e nome del satellite |
| `seg_start`, `seg_end` | inizio e fine del segmento |
| `tier` | fascia di quota del satellite |
| `location` | punto GeoJSON con la direzione geocentrica media del segmento (lon = AR, lat = DEC) |
| `track` | direzione e distanza del satellite agli estremi del segmento |
| `alt_km_mean` | quota media nel segmento |

L’alternativa più naturale sarebbe un documento per satellite, con tutta la traiettoria in un array. Un documento così però crescerebbe senza limite (fino al tetto di 16 MB di un documento BSON \[[4, «MongoDB Limits and Thresholds»](bibliografia.md)\]) e renderebbe l’indice multikey. L’indice avrebbe una chiave per ogni posizione, ma ogni chiave rimanderebbe all’intero documento, da leggere tutto anche se nel campo cade una sola posizione.

La durata del segmento è un compromesso: con segmenti più corti servono più documenti, mentre in un segmento più lungo il satellite percorre un arco più ampio. Ho scelto 30 secondi per bilanciare il numero di documenti da inserire in MongoDB con una buona risoluzione sul transito. Dentro il segmento la posizione si ricava interpolando tra i suoi estremi, senza ricalcolare l’orbita a ogni istante.

Il segmento si potrebbe salvare anche come linea tra i due vertici (un `LineString` GeoJSON) invece che come punto. Nelle prove effettuate le due forme trovano gli stessi transiti, senza errori, ma con le linee gli indici occupano nel complesso circa otto volte lo spazio che occupano con i punti. Il motivo è che un punto genera una sola chiave, mentre una linea viene coperta da fino a 20 celle \[[5](bibliografia.md)\].

## 3.3 Dal campo di ripresa a una regione di cielo

Salvare le direzioni geocentriche sposta il problema sulla query: il campo di ripresa è definito dal punto di vista dell’osservatore, e dobbiamo tradurlo in una regione di direzioni geocentriche da cercare nell’indice.

Il telescopio guarda lungo una semiretta che parte dall’osservatore, detta raggio ottico. Un satellite è visibile nel campo se questa semiretta lo intercetta.

Per effetto della parallasse, la direzione geocentrica di un satellite che vediamo nel campo non coincide con quella del telescopio; è spostata verso il nostro zenit dell’angolo di parallasse, e lo spostamento è tanto più grande quanto più il satellite è basso. Per trovarlo nell’indice dovremmo quindi cercare ogni satellite in un punto diverso, che dipende dalla sua quota. Potremmo allargare il cono di ricerca in base alla quota di ciascun satellite, oppure precalcolare la parallasse di ognuno. La parallasse però dipende dall’osservatore, ed è proprio il motivo per cui non abbiamo salvato le direzioni viste dall’osservatore.

La figura 3a mostra tutte le direzioni possibili. Ogni punto del raggio ottico corrisponde a una quota, e proiettato dal centro della Terra dà la direzione geocentrica di un satellite a quella quota. Insieme questi punti formano un arco: i punti vicini all’osservatore cadono vicino al suo zenit, mentre quelli più lontani si avvicinano alla direzione del telescopio.

![Figura 3](images/optical_ray.png)

**Figura 3.** Il raggio ottico visto dal centro della Terra (schema non in scala). (a) Proiettati dal centro O, i punti del raggio ottico formano un arco sulla sfera celeste: i punti vicini all’osservatore A cadono vicino allo zenit, quelli lontani tendono alla direzione del telescopio. (b) Il tratto di raggio che attraversa una fascia di quota si proietta su un arco molto più corto, l’escursione.

## 3.4 Le fasce di quota

Invece di allargare il cono di ricerca della query, aumentando il numero di documenti da consultare, dividiamo i satelliti in fasce di quota (gusci sferici attorno alla Terra) e cerchiamo ogni fascia separatamente tenendo conto dello spostamento dovuto alla parallasse.

Ogni documento salva la fascia in cui si trova il satellite (`tier`) e la sua quota media nel segmento. La fascia è un dato del satellite, non della singola posizione, e viene quindi ripetuta in tutti i suoi documenti. Considerando satellite e posizione come due entità in relazione uno a molti, questa scelta è un embedding del satellite nella posizione. La duplicazione è necessaria, perché un indice composto contiene solo campi dello stesso documento: per filtrare insieme per fascia e per posizione, la fascia deve stare accanto alla posizione.

Dentro una fascia il raggio ottico attraversa il guscio in un tratto breve. Proiettato sulla sfera geocentrica, questo tratto diventa un arco corto, che chiamiamo escursione (figura 3b): sono le sole direzioni in cui può trovarsi un satellite della fascia che attraversa il centro del campo.

Per ogni fascia cerchiamo quindi i satelliti in un cono che contiene la sua escursione. Il cono non è centrato sulla direzione del telescopio, ma spostato verso lo zenit di una quantità pari alla parallasse della fascia. La sua ampiezza dipende invece da quanto cambia la parallasse tra il bordo inferiore e quello superiore del guscio.

Al raggio del cono va aggiunta la semidiagonale del campo perché un satellite può attraversare il campo anche lontano dal centro. Il cono contiene così il cerchio circoscritto al campo invece del rettangolo. La semplificazione è voluta perché seguire come si spostano i quattro vertici con la parallasse sarebbe molto più complicato. Aggiungiamo infine un piccolo margine per il moto del satellite nel segmento. Centro e raggio di ogni cono dipendono solo dalla fascia e dalla richiesta, quindi il client li calcola una volta, prima della query.

![Figura 4](images/tier_cones.png)

**Figura 4.** I dodici coni di ricerca di una richiesta, uno per fascia di quota, accanto al cono unico che servirebbe senza fasce: insieme coprono una parte di cielo molto più piccola.

## 3.5 Query

### 3.5.1 Campo di ripresa

La ricerca nel campo di ripresa avviene in due stadi. Il primo è una pipeline di aggregazione di MongoDB, che unisce in un `$or` le ricerche nei dodici coni, ciascuna ristretta alla propria fascia, i risultati vengono poi raffinati sul client nel secondo stadio.

La pipeline è composta da un filtro (`$match`) e da una proiezione (`$project`), che restituisce solo i campi necessari al secondo stadio. Questa è la query per un campo di 30′ × 40′ puntato ad AR 210° e DEC +45°, da Modena (44.65° N, 10.93° E), il 10 luglio 2026 alle 17:00 UTC con una posa di 10 minuti:

``` javascript
db.positions.aggregate([
  { $match: {
      $or: [
        { tier: "T0",
          location: { $geoWithin: { $centerSphere: [ [-163.94, 44.65], 0.0550 ] } },
          seg_start: { $gte: ISODate("2026-07-10T16:59:30Z"),     // inizio della posa − 30 s
                       $lt:  ISODate("2026-07-10T17:10:00Z") } }, // fine della posa
        { tier: "T1",
          location: { $geoWithin: { $centerSphere: [ [-163.49, 44.69], 0.0466 ] } },
          seg_start: { $gte: ISODate("2026-07-10T16:59:30Z"),
                       $lt:  ISODate("2026-07-10T17:10:00Z") } },
        // ... un ramo per ciascuna delle altre dieci fasce
      ]
  } },
  { $project: { norad_id: 1, name: 1, tier: 1, seg_start: 1, alt_km_mean: 1, track: 1, location: 1 } }
])
```

La condizione su `seg_start` seleziona i segmenti che iniziano tra 30 secondi prima dell’inizio della posa e la sua fine. Siccome un segmento rappresenta 30 secondi di moto del satellite, questo margine serve a includere il segmento già in corso quando la posa comincia.

L’operatore `$or` contiene un ramo per ogni fascia, e ogni ramo chiede tre cose: che il documento appartenga alla fascia, che la sua posizione cada nel cono della fascia e che il segmento cada nella posa. La condizione sul tempo è quindi ripetuta, identica, in tutti i rami. Un documento è candidato se rispetta almeno uno dei rami.

Il cono si esprime con due operatori geospaziali di MongoDB. `$geoWithin` seleziona i documenti la cui geometria è contenuta in una regione, mentre `$centerSphere` descrive la regione come una calotta sferica, cioè la base del cono sulla sfera celeste \[[4, «\$geoWithin», «\$centerSphere»](bibliografia.md)\]. La calotta è data dal centro, in longitudine e latitudine (per noi AR e DEC), e dal raggio angolare in radianti: 0.0550 rad corrispondono ai 3.15° del cono di T0. Entrambi gli operatori sono serviti da un indice `2dsphere`.

Per questa query costruiamo l’indice composto `{tier: 1, seg_start: 1, location: "2dsphere"}`, che nelle misure si chiamerà `timefirst`. La notazione indica come è indicizzato ciascun campo: 1 ordina i valori in modo crescente, mentre `2dsphere` è l’indice geospaziale. Le chiavi sono ordinate prima per `tier`, poi per `seg_start` e infine per cella, secondo l’ordine lessicografico degli indici composti.

MongoDB pianifica separatamente ogni ramo dell’`$or`. In ogni ramo il valore di `tier` fissa la prima parte della chiave, e la condizione sul tempo restringe la seconda all’intervallo della posa. Dentro questo intervallo la calotta viene coperta con celle S2, che diventano intervalli di chiavi sul campo `location`. Il piano scorre quindi solo le chiavi della fascia, della posa e delle celle, legge i documenti trovati e controlla che la posizione cada davvero nella calotta, perché le celle la approssimano per eccesso. Il risultato sono i segmenti candidati, cioè quelli che potrebbero attraversare il campo.

La condizione sul tempo va ripetuta in ogni ramo perché l’indice la usi per limitare la scansione.

Il secondo stadio, di raffinamento, avviene sul client. Per ogni candidato interpoliamo la traiettoria a passi di un secondo e verifichiamo se la traiettoria, vista dall’osservatore, attraversa realmente il rettangolo del campo. Il risultato è l’elenco dei satelliti in transito, con gli istanti di ingresso e di uscita.

### 3.5.2 Tutti i satelliti in cielo

Per la ricerca su tutto il cielo chiediamo i satelliti visibili a un certo istante, cioè quelli sopra un’elevazione minima (15° nelle mie prove). Anche qui conta la parallasse: la distanza dal nostro zenit entro cui un satellite è visibile, misurata dal centro della Terra, cresce con la quota ed è diversa per ogni fascia. Usiamo quindi di nuovo una query per fascia.

Ogni query usa l’operatore `$geoNear`, che restituisce i documenti della fascia nel segmento in corso, ordinati per distanza dalla direzione geocentrica del nostro zenit. Con `minDistance` e `maxDistance` la ricerca procede ad anelli concentrici attorno allo zenit, fino alla distanza oltre la quale i satelliti della fascia sono sotto l’elevazione minima, e i risultati arrivano a pagine da 100. `$geoNear` deve essere il primo stadio della pipeline e non può stare dentro un `$or` \[[4, «\$geoNear (aggregation)»](bibliografia.md)\], quindi le dodici query sono indipendenti. Anche gli anelli approssimano per eccesso: il client calcola l’elevazione di ogni candidato e scarta quelli sotto il minimo.

## 3.6 Come scegliere i confini delle fasce

Resta da decidere dove tracciare i confini tra le fasce, cioè quante fasce usare e quanto spesso fare ciascun guscio. Il catalogo è molto concentrato: l’81% dei satelliti orbita sotto i 600 km, nei gusci delle grandi costellazioni come Starlink, mentre verso l’orbita geostazionaria i satelliti si diradano (figura [5](appendice.md)).

Ci sono due obiettivi contrapposti: vorremmo lo stesso numero di satelliti in ogni fascia, per distribuire il lavoro tra i rami della query, ma anche un’escursione limitata in ogni fascia, per tenere stretti i coni. Con fasce di uguale numerosità l’ultima andrebbe da circa 590 km a oltre 39000 km, con un’escursione di circa 52°, e torneremmo alla situazione del cono unico.

Ho costruito le fasce partendo dal satellite più basso e aggiungendo i satelliti in ordine di quota. Una fascia si chiude appena raggiunge un quinto del catalogo (circa 3200 satelliti), oppure appena l’escursione tra il suo satellite più basso e quello più alto supera un tetto di 5°. Poi la fascia successiva riparte dal satellite seguente. In questo modo si limitano la numerosità nella zona densa e l’escursione nella coda. Il risultato sono 12 fasce, strette sotto i 600 km e via via più spesse salendo di quota.

# 1 Introduzione

Vedere un satellite in cielo è molto comune. Dal 2019, anno del primo lancio di Starlink, sono stati lanciati circa ventimila satelliti, di cui tredicimila solo Starlink \[[3](bibliografia.md)\], e il ritmo dei lanci continua a crescere e con esso il numero di oggetti in cielo. Per chi fotografa il cielo al telescopio questo è diventato un problema concreto: un oggetto che a occhio nudo è un puntino in movimento lascia, durante la posa, una striscia che attraversa il fotogramma, e le immagini colpite sono sempre di più \[[7](bibliografia.md)\].

## 1.1 Query diretta e query inversa

Le orbite degli oggetti tracciati sono raccolte in un catalogo mantenuto dalla US Space Force e pubblicato su Space-Track \[[9](bibliografia.md)\]. CelesTrak ne distribuisce i dati \[[2](bibliografia.md)\]. Ogni oggetto è descritto in un formato detto TLE (*two-line element set*), che fotografa l’orbita del satellite a un istante di riferimento, detto epoca. Il TLE contiene la forma dell’orbita e il suo orientamento nello spazio, il punto in cui si trova il satellite lungo l’orbita e quanti giri compie al giorno. Come in un problema di fisica classica, da questi dati possiamo calcolare dove si troverà il satellite negli istanti successivi, cioè *propagarne* l’orbita, con il modello SGP4 \[[10](bibliografia.md)\]. La precisione diminuisce man mano che ci allontaniamo dall’epoca.

Ho individuato tre profili d’uso per cui un astrofilo vorrebbe conoscere la posizione dei satelliti: evitare i transiti nel campo di ripresa, osservare un satellite noto come la Stazione Spaziale Internazionale, oppure fotografare i satelliti intercettandone il transito. Il secondo caso è una query diretta: dato l’oggetto, ne propaghiamo gli elementi orbitali e sappiamo dove si troverà a una data ora. Il primo e il terzo sono invece query inverse: data una regione di cielo, quali oggetti la attraversano in un certo intervallo di tempo?

Nel catalogo pubblico, scaricato il 10 luglio 2026, ci sono 35384 oggetti in orbita terrestre, detriti inclusi, e circa 16000 satelliti attivi, quelli che useremo nel progetto. Per rispondere a una query inversa senza strumenti dedicati dovremmo propagare tutti gli oggetti e tenere quelli che cadono nella regione osservata, ripetendo il calcolo con un passo fine per tutta la durata della posa. Il calcolo va poi rifatto per ogni richiesta e per ogni utente. In questo progetto propongo invece di precalcolare le posizioni dei satelliti e di salvarle in MongoDB come *vista materializzata*, cioè una copia precalcolata da rigenerare quando arrivano TLE nuovi, così che un indice geospaziale (2dsphere) restituisca direttamente i satelliti in transito nella regione richiesta \[[4, «2dsphere Indexes»](bibliografia.md)\].

## 1.2 Il cielo come sfera

Possiamo immaginare la volta celeste come una sfera a distanza infinita, su cui ogni oggetto occupa una posizione, sia esso una stella fissa o un oggetto in movimento. In astronomia si usa tipicamente il sistema di coordinate equatoriali, che come latitudine e longitudine individua ogni punto della sfera con due angoli: l’*ascensione retta* (AR) e la *declinazione* (DEC).

Per i nostri fini ci interessa sapere che in questo sistema le stelle sono fisse, ed esprimiamo la posizione apparente di un satellite rispetto a esse. Le stelle però compiono un moto apparente dovuto alla rotazione terrestre, per cui in ogni istante vediamo una porzione di cielo diversa, che dipende dall’ora e dalla nostra posizione sulla Terra. Questa porzione si ricava dal tempo siderale locale, che indica l’AR che sta transitando sul meridiano dell’osservatore.

Anche se l’indice 2dsphere non è pensato per il cielo, possiamo usarlo per rappresentare posizioni sulla volta celeste associando l’AR alla longitudine e la DEC alla latitudine. L’AR va da 0° a 360° mentre la longitudine va da −180° a 180°, quindi le AR oltre 180° vengono riportate a valori negativi.

## 1.3 La ricerca come problema geometrico

Il campo di ripresa di una camera al telescopio misura tipicamente frazioni di grado (nei nostri esempi 30′ × 40′). Quando la montatura ha attivo l’inseguimento siderale, cioè compensa il moto apparente delle stelle, le coordinate puntate restano fisse per tutta la posa. Chiedere quali satelliti transiteranno nel campo significa quindi chiedere quali traiettorie entreranno nel rettangolo del campo durante la posa, e quando vi entrano e ne escono.

Generalmente, un oggetto è visibile se si trova sopra l’orizzonte: i satelliti visibili in un dato momento sono quelli che cadono nella calotta centrata sullo zenit dell’osservatore, che ha DEC pari alla sua latitudine e AR pari al tempo siderale locale.

In entrambi i casi, su un generico database geospaziale la ricerca diventa l’intersezione tra una figura geometrica (il rettangolo del campo o la calotta) e un insieme di punti (le posizioni degli oggetti), con un filtro sul tempo.

Con le stelle questo modello sarebbe esatto: sono così lontane che osservarle dal centro della Terra o dalla sua superficie, 6371 km più in là, non ne cambia la posizione apparente, e possiamo rappresentarle come punti di una sfera di raggio qualunque. I satelliti invece orbitano a poche centinaia di chilometri dalla superficie, e il fenomeno della parallasse complica la ricerca.

## 1.4 Obiettivo e struttura

In questa relazione ci chiediamo se convenga tenere le posizioni dei satelliti precalcolate in MongoDB, invece di calcolarle a ogni richiesta. In particolare, ci chiediamo se la risposta alla domanda “quali satelliti attraverseranno il mio campo di ripresa?” resti rapida quando lo *storico* orbitale (cioè per quante ore in avanti precalcoliamo le posizioni) si allunga, e in quali richieste il precalcolo è più veloce del calcolo su richiesta. Nella sezione [2](02-mongodb.md#2-mongodb-come-memorizza-e-cerca-i-documenti) vediamo come MongoDB salva i documenti e come li ritrova attraverso gli indici. Nella sezione [3](03-modellazione.md#3-modellazione-dalla-parallasse-al-documento) mostriamo perché la parallasse ci costringe a dividere i satelliti in fasce di quota, e che cosa rappresenta un documento. La sezione [4](04-ingestione.md#4-ingestione-aggiornamento-e-cancellazione) descrive come carichiamo e aggiorniamo i dati, e la sezione [5](05-sperimentazione.md#5-sperimentazione-e-risultati) gli esperimenti e i risultati, compreso il confronto con il calcolo su richiesta.

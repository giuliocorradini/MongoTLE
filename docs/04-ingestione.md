# 4 Ingestione, aggiornamento e cancellazione

## 4.1 Il flusso di ingestione

Il programma di ingestione popola il database con i dati necessari leggendo un set di TLE e calcolando, per ogni satellite, i segmenti da 30 secondi della finestra richiesta. Il calcolo delle posizioni è il lavoro più pesante, ma può essere diviso tra più processori. I satelliti vengono assegnati a piccoli blocchi al primo processo libero, quindi nessun processo resta fermo ad aspettare gli altri. Ogni processo ha il proprio client MongoDB e inserisce i documenti di un satellite a lotti di 1000.

L’inserimento avviene con il metodo `insertMany`, che invia al server un insieme di documenti con un solo comando. I nostri inserimenti non sono ordinati (`ordered: false`): con questa opzione il server può applicare i documenti di un lotto in un ordine qualunque, e un errore su un documento non ferma l’inserimento del resto del lotto \[[4, «db.collection.insertMany()»](bibliografia.md)\].

Nelle prove usiamo come `_id` un intero deterministico, `norad_id × 10⁶ + indice del segmento`. Ogni satellite ha quindi a disposizione un milione di segmenti, cioè circa 347 giorni di storico. Lo scopo è riprendere un caricamento interrotto. Nelle misure lo storico non è stato caricato in una volta sola: la stessa collection è cresciuta per passi, da 63 fino a 2162 segmenti per oggetto, e a ogni passo ho aggiunto qualche ora di storico.

Il programma che popola la vista per l’uso reale non estende una collection esistente, ma calcola ogni volta l’intera finestra. Se si interrompe, si ricomincia da capo, e non serve riconoscere i documenti già scritti. Per questo lascia al driver la generazione dell’`_id`, che è un `ObjectId`.[^1]

Riprendere un caricamento con l’intero non costa operazioni in più, perché l’indice su `_id` è sempre unico, anche con l’`ObjectId`. Per il server l’`ObjectId` è un valore come un altro, e il controllo di unicità avviene durante la stessa discesa nel B-tree che inserisce la chiave. Le due scelte differiscono invece nell’ordine in cui le chiavi arrivano all’indice, e l’ordine pesa sulla scrittura.

## 4.2 Indice prima o dopo il caricamento

Un indice si può popolare in due modi: crearlo sulla collection vuota, così che ogni inserimento aggiorni anche l’indice, oppure caricare prima i documenti e costruire l’indice alla fine. Le query restituiscono gli stessi risultati in entrambi i casi. Per confrontare le due strategie ho caricato gli stessi documenti nei due modi, in lotti da 1000, con l’indice `timefirst` come unico indice secondario.

**Tabella 2.** Caricamento di 5003305 documenti (313 segmenti per oggetto) con l’indice `timefirst`, mediane di 2 ripetizioni con uno scrittore e di 4 con 8.

| Variante | Scrittori | Caricamento (s) | Costruzione (s) | Totale (s) | File (MiB) | Usato (MiB) | Byte usati per chiave |
|----|----|----|----|----|----|----|----|
| a\. indice dopo il caricamento | 1 | 53.5 | 13.9 | 67.3 | 94.5 | 94.5 | 19.8 |
| a\. indice dopo il caricamento | 8 | 23.6 | 13.0 | 36.5 | 94.5 | 94.5 | 19.8 |
| b\. indice prima del caricamento | 1 | 76.7 | — | 76.7 | 295.0 | 190.3 | 39.9 |
| b\. indice prima del caricamento | 8 | 34.5 | — | 34.5 | 195.0 | 190.0 | 39.8 |

Con un solo processo scrivente il caricamento con l’indice già presente è 1.4 volte più lento, e la variante a resta più veloce anche contando la costruzione finale. Cambia soprattutto la dimensione: costruito durante il caricamento, il file dell’indice è tre volte più grande.

La differenza viene dall’ordine in cui arrivano le chiavi. Durante un `insertMany` il server assegna a ogni documento il `RecordId` successivo, quindi la collection riceve le chiavi in ordine e riempie una pagina dopo l’altra. L’indice `timefirst` invece le riceve in un ordine diverso dal proprio. I documenti arrivano un satellite alla volta, ciascuno con tutti i suoi istanti, e le chiavi del satellite successivo vanno inserite in mezzo a quelle già scritte. Quando una pagina piena riceve una chiave nuova, il database la divide, e le pagine che ne nascono restano in parte vuote finché non arrivano altre chiavi nel loro intervallo \[[11](bibliografia.md)\]. Costruito dopo il caricamento, invece, l’indice riceve le chiavi da un ordinamento esterno \[[4, «Index Builds on Populated Collections»](bibliografia.md)\], tutte in ordine, e le pagine si riempiono una dopo l’altra.

Le statistiche che WiredTiger tiene per ogni indice, lette con `$collStats`, lo confermano. Con l’indice costruito dopo, ogni chiave occupa 19.8 byte e nessuna pagina viene divisa. Con l’indice creato prima, ogni chiave occupa 39.9 byte, il doppio, quindi le pagine sono in media piene circa a metà. Durante il caricamento il database divide 14289 pagine. Lo stesso vale con la cella prima del tempo (l’indice `prod` della sezione [5](05-sperimentazione.md#5-sperimentazione-e-risultati)).

Con 8 scrittori in parallelo il caricamento accelera in entrambe le varianti e i byte per chiave restano gli stessi, perché con `timefirst` le chiavi arrivano fuori ordine già con uno scrittore solo. La costruzione finale dura invece sempre 13–14 s, quindi con 8 scrittori le due varianti si equivalgono (36.5 contro 34.5 s, e i totali delle ripetizioni si sovrappongono). Per un caricamento massiccio ho scelto la variante a con più processi: a parità di tempo, il file dell’indice è circa la metà.

## 4.3 Aggiornamento e cancellazione

Un TLE invecchia: la posizione che se ne ricava diventa meno precisa man mano che ci si allontana dalla sua epoca, e ogni giorno ne vengono pubblicati di nuovi. Per tenere aggiornata la vista dobbiamo sostituire i segmenti futuri con quelli calcolati dai TLE nuovi ed eliminare quelli usciti dalla finestra precalcolata, mentre i client continuano a interrogarla.

Partiamo da una vista di cinque milioni di documenti. L’aggiornamento ne sostituisce circa la metà, perché quasi tutti i satelliti hanno un TLE nuovo, ed elimina un terzo dei segmenti, ormai scaduti. Per i dati che scadono MongoDB offre gli indici TTL (*time to live*): un processo del server scorre l’indice ogni 60 secondi e cancella i documenti più vecchi della durata indicata \[[4, «TTL Indexes»](bibliografia.md)\]. Per sostituire un documento esiste invece l’*upsert*, che lo inserisce se non lo trova. Ho provato quattro strategie, con un solo processo che scrive.

**Tabella 3.** Le quattro strategie di aggiornamento.

| \# | Strategia | Come funziona |
|----|----|----|
| 1 | Naive | Cancello i segmenti futuri dei satelliti con un TLE nuovo, inserisco quelli ricalcolati, infine cancello i segmenti scaduti. |
| 2 | TTL e job | Un indice TTL su `seg_start` cancella i segmenti scaduti, mentre un job sostituisce i segmenti futuri con quelli nuovi che hanno lo stesso `_id`. |
| 3 | Una collection per import | Carico la vista nuova in una collection separata, costruisco l’indice e la metto al posto della vecchia, che viene eliminata nello stesso comando. |
| 4 | In place | Sostituisco ogni segmento futuro con quello nuovo che ha lo stesso `_id`, poi cancello i segmenti scaduti. |

Durante l’aggiornamento due lettori ripetono in ciclo le richieste nel campo di ripresa. Ogni segmento porta l’epoca del TLE da cui è calcolato, quindi il lettore confronta ogni risposta con quella attesa prima e dopo l’aggiornamento. Una risposta è incoerente se perde segmenti, li duplica o mescola le due versioni.

**Tabella 4.** Aggiornamento della vista con l’indice `timefirst`: durata nelle due ripetizioni, mediane per le altre colonne. Prima dell’aggiornamento lo storage occupa circa 550 MiB e l’indice 95 MiB.

| Strategia | Durata update | Risposte incoerenti | Storage dopo | `timefirst` dopo |
|----|----|----|----|----|
| naive | 86–125 s | 37% (satelliti spariti) | 1218 MiB | 420 MiB |
| TTL e job | 227–235 s | 45% (versioni mescolate) | 1220 MiB | 459 MiB |
| collection per import | 48 s | 0 | 360 MiB | 63 MiB |
| in place | 170–183 s | 40% (versioni mescolate) | 1096 MiB | 458 MiB |

In MongoDB una scrittura su un singolo documento è atomica, ma un’operazione su molti documenti non lo è nel suo insieme \[[4, «Atomicity and Transactions»](bibliografia.md)\]. Chi legge durante l’aggiornamento vede quindi la collection a metà. Con la strategia naive i satelliti aggiornati spariscono dai risultati per più di un minuto, mentre con il TTL e con la sostituzione in place le risposte mescolano TLE vecchi e nuovi. Solo con la collection separata ogni risposta è tutta vecchia o tutta nuova. Il cambio avviene con `renameCollection`, che invalida i cursori aperti \[[4, «renameCollection»](bibliografia.md)\]: le poche query in corso si interrompono e vanno ripetute.

Le strategie che modificano la collection in uso la lasciano circa due volte più grande, pur con meno dati. WiredTiger riusa lo spazio liberato dalle cancellazioni ma non lo restituisce al sistema operativo \[[4, «FAQ: MongoDB Storage»](bibliografia.md)\], e gli indici restano pieni di pagine divise, come nella sezione [4.2](#42-indice-prima-o-dopo-il-caricamento). Il TTL è anche la strategia più lenta. Richiede un indice in più solo per le cancellazioni, e cancella in ordine di tempo documenti scritti un satellite alla volta, toccando pagine sparse in tutta la collection. La latenza dei lettori, invece, cambia poco con tutte le strategie.

Per una vista ricalcolata a ogni import conviene quindi costruire una collection nuova e sostituire la vecchia in un colpo solo: è la strategia più veloce, l’unica coerente per chi legge e l’unica che lascia indici compatti. Una transazione multi-documento darebbe la stessa coerenza, ma per default deve durare meno di un minuto e viene annullata se mette sotto pressione la cache di WiredTiger \[[4, «Transactions: Production Considerations»](bibliografia.md)\], quindi non l’abbiamo provata.

[^1]: Un `ObjectId` occupa 12 byte: 4 contengono l’istante di creazione in secondi, 5 sono un valore casuale generato una volta per ogni processo client, e 3 sono un contatore che parte da un valore casuale e cresce a ogni nuovo `ObjectId` \[[4, «ObjectId()»](bibliografia.md)\]. Gli `ObjectId` sono quindi ordinati per istante di creazione in modo approssimato \[[4, «BSON Types»](bibliografia.md)\]: nello stesso secondo, quelli generati da processi diversi sono ordinati dal valore casuale del processo, non dall’istante.

# 2 MongoDB: come memorizza e cerca i documenti

## 2.1 Documenti e collection

In MongoDB l’unità base dell’informazione è il documento. Un documento è simile a un dizionario chiave-valore tipizzato e viene memorizzato in BSON, un’estensione binaria del JSON \[[4, «Documents»](bibliografia.md)\]. I documenti sono raggruppati in collection e non devono seguire una struttura fissa: possono omettere i valori mancanti o contenere altri documenti (*embedding*), così che i dati letti insieme siano anche salvati insieme.

Ogni documento ha un identificativo univoco, il campo `_id`, scelto dall’utente oppure generato automaticamente come `ObjectId` (un valore che combina un timestamp, un numero casuale e un contatore) \[[4, «Documents», «ObjectId()»](bibliografia.md)\]. Su disco lo storage engine predefinito, WiredTiger, salva la collection come una tabella ordinata per `RecordId`, un identificativo crescente che il database assegna a ogni documento al momento dell’inserimento \[[6](bibliografia.md)\]. Rispetto ai campi dei documenti, però, questa tabella non ha alcun ordine: se cerchiamo i documenti con un certo valore di un campo, l’unico modo per trovarli è leggere la collection dall’inizio alla fine.

## 2.2 Indici e B-tree

Per limitare il numero di documenti letti, MongoDB permette di creare indici sui campi dei documenti \[[4, «Indexes»](bibliografia.md)\]. Un indice conserva i valori di uno o più campi in forma ordinata, insieme al riferimento al documento da cui provengono. Gli indici sono B-tree: le pagine interne guidano la discesa, mentre le foglie contengono le chiavi ordinate \[[11](bibliografia.md)\]. Anche con decine di milioni di chiavi bastano poche pagine per arrivare alla foglia cercata, e un intervallo di valori si legge scorrendo foglie contigue.

Anche la collection è un B-tree, con chiave il `RecordId` e valore il documento. La chiave di un indice punta al `RecordId` del documento \[[6](bibliografia.md)\], quindi trovare un documento tramite un indice significa scendere prima nel B-tree dell’indice e poi in quello della collection. MongoDB crea sempre un indice unico su `_id`, che garantisce l’unicità degli identificativi \[[4, «Indexes»](bibliografia.md)\].

Gli indici hanno un costo in scrittura: ogni inserimento, modifica o cancellazione di un documento deve aggiornare tutti gli indici della collection, inserendo o togliendo una chiave nella foglia giusta e, se la pagina è piena, dividendola in due.

## 2.3 Indici composti e multikey

Un indice può riguardare un solo campo oppure più campi, anche di tipi diversi: in questo caso parliamo di indice composto. La chiave è la concatenazione dei valori dei campi, e le chiavi sono ordinate prima sul primo campo, poi sul secondo e così via. Ad esempio l’indice `{tier, seg_start, location}` che ho usato per le posizioni dei satelliti ordina per fascia di quota (una stringa), poi per istante, poi per posizione sulla sfera.

Un indice composto serve anche alle query su un suo prefisso, per esempio su `tier` e `seg_start` \[[4, «Compound Indexes»](bibliografia.md)\]. Con un campo `2dsphere`, però, la query deve filtrare anche sulla posizione: un indice che contiene un campo `2dsphere` ignora i documenti privi di quel campo, e MongoDB non lo usa per una query che non filtra sulla posizione \[[4, «2dsphere Indexes», «Sparse Indexes»](bibliografia.md)\].

Gli indici composti non vanno confusi con gli indici multikey, costruiti su un campo di tipo array: l’indice contiene una chiave per ogni elemento dell’array, e tutte puntano allo stesso documento \[[4, «Multikey Indexes»](bibliografia.md)\].

## 2.4 Indici geospaziali

Per i dati spaziali MongoDB offre due tipi di indice: `2d`, per coordinate cartesiane su un piano, e `2dsphere`, per coordinate su una sfera \[[4, «2dsphere Indexes»](bibliografia.md)\]. I dati sono espressi in GeoJSON, uno standard che descrive in JSON punti, linee e poligoni sulla superficie terrestre.

Per ordinare posizioni su una sfera in un B-tree, `2dsphere` usa S2, una libreria di geometria sferica che divide la sfera in celle \[[1](bibliografia.md)\]. Immaginiamo di proiettare sulla sfera le sei facce di un cubo, e di dividere ogni faccia in quattro celle, ognuna di queste in altre quattro, e così via per trenta livelli: una cella dell’ultimo livello misura circa un centimetro sulla superficie terrestre. Le celle sono numerate seguendo una curva di Hilbert, per cui numeri vicini indicano sempre celle vicine sulla sfera, mentre due celle vicine non hanno sempre numeri vicini. Ogni cella ha così un identificativo intero, e questo numero è la chiave dell’indice (figura 1).

<p><img src="images/s2_curve.png" height="300" alt="Figura 1">
<img src="images/s2_face1.jpg" height="300" alt="Figura 1"></p>

**Figura 1.** A sinistra, la curva S2 dopo cinque livelli di suddivisione: una sola linea continua passa vicino a ogni punto della sfera. A destra, una faccia del cubo: ogni cella si divide in quattro figlie, il cui numero estende quello della madre (la cella 1 contiene 10, 11, 12 e 13), e l’ordine dei numeri segue la curva. Fonte: s2geometry.io \[[1](bibliografia.md)\].

Un punto diventa una sola chiave nel B-tree: l’identificativo della cella più piccola che lo contiene. Una regione di ricerca, per esempio una calotta, viene invece coperta da un piccolo insieme di celle di dimensioni diverse, e ogni cella corrisponde a un intervallo contiguo di identificativi: cercare i punti nella regione diventa una serie di ricerche per intervallo nel B-tree. Le celle però approssimano la regione per eccesso, quindi i documenti trovati vanno poi controllati con la geometria esatta. Lo stesso meccanismo vale per una geometria salvata in un documento: una linea o un poligono vengono coperti da più celle, fino a 20 \[[5](bibliografia.md)\], e generano altrettante chiavi nell’indice.

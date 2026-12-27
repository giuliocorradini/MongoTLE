# 6 Conclusioni

In questo lavoro abbiamo usato MongoDB come vista materializzata delle posizioni dei satelliti, precalcolate dai TLE. Ogni documento descrive un satellite in un segmento di 30 secondi, e un unico indice composto su fascia di quota, istante e posizione nel cielo serve le ricerche. Abbiamo messo alla prova il sistema fino a 34.6 milioni di documenti, cioè 18 ore di storico, su un solo computer.

La risposta alla domanda di ricerca dipende dalla richiesta. Nel campo di ripresa il precalcolo conviene: il sistema risponde in 68 ms al p50, la latenza non cresce con lo storico fino a 18 ore, e con una posa di 10 minuti è circa tre volte più veloce del calcolo su richiesta. Sul cielo intero, invece, il calcolo su richiesta resta più veloce. Senza un indice applicativo la stessa richiesta nel campo impiega 51 s.

In scrittura conviene costruire l’indice dopo il caricamento, perché così risulta più compatto. Per gli aggiornamenti conviene costruire una collection nuova e sostituire la vecchia con un cambio di nome: è la strategia più veloce e l’unica coerente per chi legge.

Da questi risultati ricaviamo alcune indicazioni più generali su un sistema NoSQL a documenti. Il modello a documenti si adatta bene a dati geospaziali e temporali: un documento per segmento tiene insieme posizione, tempo e fascia, e basta un solo indice composto per cercarli. Le prestazioni dipendono però dal progetto degli indici più che dal volume dei dati: cambiando la forma della query e l’ordine dei campi, la latenza ha smesso di crescere con lo storico. Anche le regole generali, come la ESR, vanno applicate a come è fatto il dato. Infine, il database non è sempre la scelta giusta: quando la risposta si calcola in pochi millisecondi, come per il cielo intero, precalcolare non conviene.

Restano da misurare il comportamento con più utenti contemporanei e lo scaling orizzontale su più nodi.

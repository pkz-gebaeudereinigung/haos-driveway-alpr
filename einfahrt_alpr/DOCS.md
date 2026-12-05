# Einfahrt ALPR · Home Assistant OS

Ereignisgesteuerte Fahrzeug- und Kennzeichenerkennung für lokale, bereits
vorhandene Kameras. Ein kurz geöffneter HTTP-MJPEG-Stream liefert die Bilder.
YOLOX verfolgt Fahrzeugrahmen. FastALPR gleicht nur die lokal freigegebenen
Kennzeichen exakt ab. Der Build lädt die frei verfügbaren Modelle. Bei der
Erkennung selbst werden weder Bilder noch Kennzeichen an einen OCR-Dienst gesendet.

## Installation und Konfiguration

1. Unter **Einstellungen → Apps → App-Store → ⋮ → Repositories** die URL
   dieses GitHub-Repositorys eintragen und **Einfahrt ALPR** installieren.
2. Unter **Konfiguration** ausschließlich lokal setzen:
   - **camera_entity**: die vorhandene Stream-Entität der Kamera.
   - **motion_entity**: den vorhandenen Binärsensor für Bewegung.
   - **plates**: die Liste der freigegebenen Kennzeichen.
   - **roi**: vier relative Werte `links,oben,rechts,unten` im Bereich 0 bis 1.
     Nur die eigene Einfahrt einschließen.
   - **direction_axis**, **inside**, **boundary**, **margin**: Achse, Innenseite,
     Linie und Totband innerhalb des Ausschnitts.
   - **timezone**: IANA-Zeitzone für Push-Zeitangaben. **notify_service** erst
     für einen späteren Produktivtest konfigurieren.
   - Optional **vehicle_event_entity**: eine bestätigte Fahrzeug-Ereignisentität
     derselben Kamera. Leerlassen, wenn die Integration nur Bewegung meldet.
3. **production_allowed** auf `false` belassen. App starten und ihre
   Weboberfläche öffnen. **test_on_start** ist standardmäßig aktiv. Eine
   unvollständige Konfiguration verhindert den Zugriff auf Kamerabilder.
   Die Weboberfläche erlaubt jederzeit das Ausschalten oder erneute Scharfschalten.

Die App benötigt keinen Host-Port, keine öffentliche Freigabe und keinen
Account für Kennzeichenerkennung. Sie nutzt den Supervisor für vorhandene
Home-Assistant-Entitäten. Die Oberfläche ist als Admin-Ingress konfiguriert.

## Fahrtest und Aktualisierung

Für den Test einmal in die Einfahrt fahren. Eine vorherige bestätigte Ausfahrt ist nicht erforderlich. Im Testmodus werden keine Pushs
verschickt. Die Berichte zeigen Zeit bis zum Bild, Erkennungsdauer und
Messwerte der beiden Backends auf denselben Frames. Eine Bestätigung braucht eine Fahrzeugspur in Einfahrtrichtung und mindestens
einen eindeutig derselben Spur zugeordneten exakten Kennzeichentreffer mit
einer minimalen OCR-Zeichenkonfidenz von 0,92. Die Linienquerung kann vor oder
nach der Kennzeichenlesung liegen. Schwächere Treffer lösen keinen Push aus.
Die Linie und der Toleranzbereich beziehen sich auf den konfigurierten
Bildausschnitt. Die Berichte nennen Positionsverlauf, relative Fahrzeuggröße,
Treffer freigegebener Kennzeichen und die Entscheidung pro Spur. Im
Produktivmodus erfassen sie auch die Zeit von der Erkennung des Ring-Auslösers
bis zur Annahme der Push-Anfrage durch Home Assistant. Parkende und ausfahrende Fahrzeuge werden ignoriert. Für dasselbe
Kennzeichen gilt standardmäßig eine Sperre von 180 Sekunden. Die App versucht
höchstens einen erneuten Streamabruf, falls der erste weniger als drei
unterschiedliche Einzelbilder liefert. Produktionsbetrieb erfordert die separate Freigabe `production_allowed`.
Anschließend kann der Modus in der Weboberfläche aktiviert oder mit
`production_on_start` ausdrücklich für den App-Start gewählt werden.
Beide Produktivoptionen sind im Auslieferungszustand ausgeschaltet.

Updates erscheinen im App-Store nach Veröffentlichung einer neuen
`version` in diesem Repository. Beim Entfernen zuerst die App stoppen,
dann die App samt Daten deinstallieren und das Repository aus dem Store
entfernen. Es werden keine bestehenden Automationen bearbeitet.

## Direkter Ring-MQTT-Stream

`rtsp_url` kann lokal auf den internen Ring-MQTT-Livestream des
Kamerageräts zeigen. Der Server muss über das Supervisor-App-Netz erreichbar
sein. Es wird kein Host-Port benötigt. Bei leerem Feld bleibt die
Home-Assistant-Kameraquelle aktiv. Der RTSP-Decoder läuft nur während des
Ereignisses. Kamerabilder werden nicht gespeichert.

Der Stream endet nach einer bestätigten Ankunft, beim Ablauf des Zeitlimits
oder wenn über mindestens vier Sekunden und sechs frische Bilder kein
Fahrzeug im Einfahrtsbereich erkannt wurde.

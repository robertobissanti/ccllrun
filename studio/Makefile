# ccllrun Studio — build dell'app macOS nativa.
#
#   make            costruisce "ccllrun Studio.app"
#   make run        build + apre l'app
#   make serve      solo server (senza finestra), per sviluppo / LAN
#   make dist       pacchetti della release in dist/ (solo file committati)
#   make clean
#
# Approccio (launcher C + WKWebView + bundle) derivato da DStudio
# di Giuseppe Perrotta (BSD-3): https://github.com/sk8erboi17/DStudio

APP      := ccllrun Studio.app
BIN      := $(APP)/Contents/MacOS/ccllrun-studio
PYTHON   ?= $$HOME/.ccllrun/venv/bin/python

.PHONY: all run serve dist clean

all: $(BIN)

$(BIN): native/app.cc native/webview.h native/Info.plist native/AppIcon.icns server.py permtool.py web/index.html web/icon.svg web/mark.svg web/vendor/mathjax/tex-svg.js web/vendor/xterm/xterm.js web/lang/it.json web/lang/en.json web/lang/es.json web/lang/fr.json web/lang/de.json web/lang/pt.json ../ccllrun ../proxy.py ../ggufinfo.py ../tune.py
	@mkdir -p "$(APP)/Contents/MacOS" "$(APP)/Contents/Resources/web"
	clang++ -x objective-c++ -std=c++17 -O2 -mmacosx-version-min=12.0 -Wunguarded-availability \
	    native/app.cc -o "$(BIN)" \
	    -framework WebKit -framework Cocoa -framework UniformTypeIdentifiers
	cp native/Info.plist "$(APP)/Contents/Info.plist"
	cp native/AppIcon.icns "$(APP)/Contents/Resources/AppIcon.icns"
	cp server.py "$(APP)/Contents/Resources/server.py"
	cp permtool.py "$(APP)/Contents/Resources/permtool.py"
	cp web/index.html web/icon.svg web/mark.svg "$(APP)/Contents/Resources/web/"
	cp -R web/vendor "$(APP)/Contents/Resources/web/"
	cp -R web/lang "$(APP)/Contents/Resources/web/"
	cp ../ccllrun "$(APP)/Contents/Resources/ccllrun"
	cp ../proxy.py "$(APP)/Contents/Resources/proxy.py"
	cp ../ggufinfo.py "$(APP)/Contents/Resources/ggufinfo.py"
	cp ../tune.py "$(APP)/Contents/Resources/tune.py"
	chmod +x "$(APP)/Contents/Resources/ccllrun"
	cp ../LICENSE native/LICENSE.DStudio web/vendor/THIRD_PARTY_LICENSES.txt "$(APP)/Contents/Resources/"
	rm -rf "$(APP)/Contents/Resources/__pycache__"
	xattr -cr "$(APP)"
	codesign --force -s - "$(APP)"
	@touch "$(APP)"
	@echo "✓ $(APP)"

run: all
	open "$(APP)"

serve:
	STUDIO_PORT=$${STUDIO_PORT:-8770} $(PYTHON) server.py

# Si costruisce da un export pulito di HEAD, fuori dalla cartella sincronizzata.
dist:
	./dist.sh

clean:
	rm -rf "$(APP)"

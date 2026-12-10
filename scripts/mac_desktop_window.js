ObjC.import('AppKit');
ObjC.import('WebKit');

let app, window, web, pingURL, timer, lastFrame;
let failures = 0, activation = 0;

function raiseWindow() {
    window.makeKeyAndOrderFront(null);
    window.makeFirstResponder(web);
    app.activateIgnoringOtherApps(true);
}

ObjC.registerSubclass({
    name: 'PlaygroundWindow',
    superclass: 'NSWindow',
    methods: {
        'canBecomeKeyWindow': { types: ['bool', []], implementation: () => true },
        'canBecomeMainWindow': { types: ['bool', []], implementation: () => true }
    }
});

function fitVisibleFrame() {
    const screen = $.NSScreen.mainScreen;
    if (!screen || screen.isNil()) return false;
    const frame = screen.visibleFrame;
    const key = [frame.origin.x, frame.origin.y, frame.size.width, frame.size.height].join(',');
    if (lastFrame !== key) {
        window.setFrameDisplay(frame, true);
        lastFrame = key;
    }
    return true;
}

ObjC.registerSubclass({
    name: 'PlaygroundWindowMonitor',
    methods: {
        'tick:': {
            types: ['void', ['id']],
            implementation: function () {
                try {
                    fitVisibleFrame();
                    const request = $.NSURLRequest.requestWithURLCachePolicyTimeoutInterval(
                        pingURL, $.NSURLRequestReloadIgnoringLocalCacheData, 0.3
                    );
                    const bytes = $.NSURLConnection.sendSynchronousRequestReturningResponseError(
                        request, null, null
                    );
                    if (bytes && !bytes.isNil()) {
                        failures = 0;
                        const json = $.NSString.alloc.initWithDataEncoding(bytes, $.NSUTF8StringEncoding);
                        const state = JSON.parse(ObjC.unwrap(json));
                        if (state.activation > activation) {
                            activation = state.activation;
                            raiseWindow();
                        }
                        return;
                    }
                } catch (error) {
                    // A closed server also causes a failed HTTP connection.
                }
                if (++failures >= 2) {
                    timer.invalidate;
                    app.terminate(null);
                }
            }
        }
    }
});

function run(args) {
    app = $.NSApplication.sharedApplication;
    const screen = $.NSScreen.mainScreen;
    if (!screen || screen.isNil()) throw Error('未能连接 macOS 图形桌面');
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    window = $.PlaygroundWindow.alloc.initWithContentRectStyleMaskBackingDefer(
        screen.visibleFrame, $.NSWindowStyleMaskBorderless, $.NSBackingStoreBuffered, false
    );
    window.setTitle('桌面图标三合一游乐场');
    window.setRestorable(false);
    window.setReleasedWhenClosed(false);
    window.setBackgroundColor($.NSColor.colorWithSRGBRedGreenBlueAlpha(0.035, 0.063, 0.079, 1));
    window.setCollectionBehavior($.NSWindowCollectionBehaviorFullScreenNone);
    const configuration = $.WKWebViewConfiguration.alloc.init;
    configuration.setWebsiteDataStore($.WKWebsiteDataStore.nonPersistentDataStore);
    web = $.WKWebView.alloc.initWithFrameConfiguration(window.contentView.bounds, configuration);
    web.setAutoresizingMask($.NSViewWidthSizable | $.NSViewHeightSizable);
    window.setContentView(web);
    web.loadRequest($.NSURLRequest.requestWithURL($.NSURL.URLWithString(args[0])));
    pingURL = $.NSURL.URLWithString(args[1]);
    const monitor = $.PlaygroundWindowMonitor.alloc.init;
    timer = $.NSTimer.timerWithTimeIntervalTargetSelectorUserInfoRepeats(0.4, monitor, 'tick:', null, true);
    $.NSRunLoop.mainRunLoop.addTimerForMode(timer, $.NSRunLoopCommonModes);
    fitVisibleFrame();
    raiseWindow();
    app.run;
}

ObjC.import('AppKit');

function jsString(value) {
    return value ? ObjC.unwrap(value) || '' : '';
}

function run(args) {
    const workspace = $.NSWorkspace.sharedWorkspace;
    switch (args[0]) {
    case 'desktop': {
        const urls = $.NSFileManager.defaultManager.URLsForDirectoryInDomains(
            $.NSDesktopDirectory, $.NSUserDomainMask
        );
        return jsString(urls.firstObject.path);
    }
    case 'wallpaper': {
        const screen = $.NSScreen.mainScreen;
        if (!screen || screen.isNil()) return '{}';
        const frame = screen.visibleFrame.size;
        const imageURL = workspace.desktopImageURLForScreen(screen);
        const options = workspace.desktopImageOptionsForScreen(screen);
        return JSON.stringify({
            path: imageURL && !imageURL.isNil() ? jsString(imageURL.path) : '',
            screen: { width: frame.width, height: frame.height, scale: screen.backingScaleFactor },
            fit: options && !options.isNil()
                && Number(ObjC.unwrap(options.objectForKey($.NSWorkspaceDesktopImageScalingKey)))
                    === Number($.NSImageScaleProportionallyUpOrDown)
                ? 'contain' : 'cover'
        });
    }
    case 'choose-folder':
    case 'choose-files': {
        const folders = args[0] === 'choose-folder';
        const app = $.NSApplication.sharedApplication;
        app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
        const panel = $.NSOpenPanel.openPanel;
        panel.setTitle(folders ? '选择归档文件夹' : '选择参赛文件');
        panel.setPrompt(folders ? '作为归档文件夹' : '加入参赛名单');
        panel.setCanChooseFiles(!folders);
        panel.setCanChooseDirectories(folders);
        panel.setCanCreateDirectories(folders);
        panel.setAllowsMultipleSelection(!folders);
        panel.setResolvesAliases(false);
        panel.setDirectoryURL($.NSURL.fileURLWithPath(args[1]));
        app.activateIgnoringOtherApps(true);
        // JXA may bridge NSInteger to a string. Compare values in the same type.
        const answer = Number(panel.runModal);
        const accepted = answer === Number($.NSModalResponseOK);
        if (folders) return JSON.stringify({path: accepted ? jsString(panel.URL.path) : null});
        const paths = [];
        if (accepted) {
            const urls = panel.URLs;
            for (let i = 0; i < Number(urls.count); i++) paths.push(jsString(urls.objectAtIndex(i).path));
        }
        return JSON.stringify({paths});
    }
    case 'icons': {
        const raw = $.NSString.stringWithContentsOfFileEncodingError(args[1], $.NSUTF8StringEncoding, null);
        const paths = JSON.parse(jsString(raw));
        let written = 0;
        for (const entry of paths) {
            try {
                const icon = workspace.iconForFile(entry.path);
                icon.setSize($.NSMakeSize(128, 128));
                const bitmap = $.NSBitmapImageRep.alloc
                    .initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
                        null, 128, 128, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0
                    );
                $.NSGraphicsContext.saveGraphicsState;
                try {
                    $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(bitmap));
                    icon.drawInRect($.NSMakeRect(0, 0, 128, 128));
                } finally {
                    $.NSGraphicsContext.restoreGraphicsState;
                }
                const png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $.NSDictionary.dictionary);
                if (png.writeToFileAtomically(args[2] + '/' + entry.key + '.png', true)) written++;
            } catch (error) {
                // A missing or unavailable icon is represented by the built-in fallback.
            }
        }
        return JSON.stringify({ written });
    }
    case 'trash': {
        const url = $.NSURL.fileURLWithPath(args[1]);
        const output = $();
        const error = $();
        const ok = $.NSFileManager.defaultManager.trashItemAtURLResultingItemURLError(url, output, error);
        if (!ok) throw Error(!error.isNil() ? jsString(error.localizedDescription) : '废纸篓不可用');
        return JSON.stringify({ trashPath: !output.isNil() ? jsString(output.path) : '' });
    }
    default:
        throw Error('Unrecognized command');
    }
}

import CoreServices
import Foundation

public enum AttachmentQuarantine {
    public static func mark(_ file: URL) throws {
        var values = URLResourceValues()
        values.quarantineProperties = [kLSQuarantineTypeKey as String: kLSQuarantineTypeOtherDownload as String]
        var quarantined = file
        try quarantined.setResourceValues(values)
    }

    static func isMarked(_ file: URL) -> Bool {
        (try? URL(filePath: file.path).resourceValues(forKeys: [.quarantinePropertiesKey]))?
            .quarantineProperties != nil
    }
}
